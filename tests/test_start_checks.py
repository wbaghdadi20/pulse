"""The API, the worker and beat refuse to start with a setting out of its bounds.

Each test starts the real process, with the command line the image (Dockerfile's
CMD) or compose.yaml gives it, and nothing listening at the Postgres address: the
settings checks must need neither Postgres nor Redis.
"""

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
START_TIMEOUT_S = 60
# Nothing listens on port 9 (discard) on a test machine: a connection is refused.
NOWHERE = "127.0.0.1"

PROCESSES = ["api", "worker", "beat"]
# Processes that run the checks: gunicorn's two workers (gunicorn.conf.py's
# default), the worker's and beat's main process.
CHECKING_PROCESSES = {"api": 2, "worker": 1, "beat": 1}


def image_command() -> list[str]:
    (line,) = [
        line
        for line in (ROOT / "Dockerfile").read_text().splitlines()
        if line.startswith("CMD ")
    ]
    command: list[str] = json.loads(line.removeprefix("CMD "))
    return command


def compose_command(service: str) -> list[str]:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    return shlex.split(services[service]["command"])


def base_env(tmp_path: Path) -> dict[str, str]:
    """A complete environment of its own, so the test machine's .env plays no part."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "DJANGO_SECRET_KEY": "start-checks-test",
        "DJANGO_ALLOWED_HOSTS": "localhost",
        "POSTGRES_DB": "pulse",
        "POSTGRES_USER": "pulse",
        "POSTGRES_PASSWORD": "pulse",
        "POSTGRES_HOST": NOWHERE,
        "POSTGRES_PORT": "9",
        "CELERY_BROKER_URL": f"redis://{NOWHERE}:9/0",
        "PULSE_REDIS_URL": f"redis://{NOWHERE}:9/1",
        "PULSE_JWT_SECRET": "start-checks-test-0123456789abcdef0123456789abcdef",
        "PULSE_SECRETS_KEY": Fernet.generate_key().decode(),
        "PULSE_LOG_LEVEL": "INFO",
    }


@dataclass
class Start:
    process: str
    command: list[str]
    env: dict[str, str]


def start_for(process: str, tmp_path: Path) -> Start:
    """The production command line, run with this interpreter."""
    env = base_env(tmp_path)
    if process == "api":
        program, *args = image_command()
        # Port 0: the system picks a free one, and gunicorn logs which.
        args += ["--bind", "127.0.0.1:0"]
        return Start(process, [sys.executable, "-m", program, *args], env)
    program, *args = compose_command(process)
    if process == "worker":
        # A broker in the worker's own memory: "ready" without Redis, and one
        # child process instead of one per CPU.
        env["CELERY_BROKER_URL"] = "memory://"
        args += ["--concurrency", "1"]
    if process == "beat":
        args[args.index("--schedule") + 1] = str(tmp_path / "celerybeat-schedule")
    return Start(process, [sys.executable, "-m", program, *args], env)


@dataclass
class Outcome:
    started: bool
    returncode: int | None
    output: str


def api_answers(port: int) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/health", headers={"Host": "localhost"}
    )
    try:
        with urllib.request.urlopen(request, timeout=1) as answer:
            return bool(answer.status == 200)
    except OSError:
        return False


def api_port(output: str) -> int | None:
    listening = re.search(r"Listening at: http://127\.0\.0\.1:(\d+)", output)
    return int(listening[1]) if listening else None


def started(process: str, output: str) -> bool:
    if process == "api":
        port = api_port(output)
        return port is not None and api_answers(port)
    if process == "worker":
        return " ready." in output
    return "beat: Starting..." in output


@pytest.fixture
def run(tmp_path: Path) -> Iterator[object]:
    processes: list[subprocess.Popen[bytes]] = []

    def run_process(process: str, **settings: str | None) -> Outcome:
        """A setting given as None is left out of the environment."""
        start = start_for(process, tmp_path)
        for name, value in settings.items():
            if value is None:
                start.env.pop(name, None)
            else:
                start.env[name] = value
        log = tmp_path / f"{process}.log"
        with log.open("wb") as out:
            proc = subprocess.Popen(
                start.command,
                cwd=ROOT,
                env=start.env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        processes.append(proc)
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            returncode = proc.poll()
            output = log.read_text(errors="replace")
            if returncode is not None:
                return Outcome(False, returncode, output)
            if (
                started(process, output)
                and checks_ran(output) >= CHECKING_PROCESSES[process]
            ):
                if port := api_port(output):
                    for _ in range(3):  # more requests: the checks do not run again
                        assert api_answers(port)
                stop(proc)
                return Outcome(True, None, log.read_text(errors="replace"))
            time.sleep(0.2)
        stop(proc)
        pytest.fail(
            f"{process} neither started nor exited in {START_TIMEOUT_S} s:\n"
            + log.read_text(errors="replace")
        )

    yield run_process
    for proc in processes:
        stop(proc)


def stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def checks_ran(output: str) -> int:
    return output.count("settings checked at start")


@pytest.mark.parametrize("process", PROCESSES)
def test_starts_with_the_default_settings(run, process):
    outcome = run(process)

    assert outcome.started, outcome.output
    assert checks_ran(outcome.output) == CHECKING_PROCESSES[process], outcome.output
    # With no Postgres, public's tables are not checked, and the start goes on.
    assert outcome.output.count("(pulse.W005)") == CHECKING_PROCESSES[process]
    assert (
        outcome.output.count("database checked at start")
        == (CHECKING_PROCESSES[process])
    )


def test_a_host_that_sets_no_grace_period_gets_the_templates_30_days(tmp_path):
    read = subprocess.run(
        [
            sys.executable,
            "-c",
            "from config import settings; print(settings.PULSE_GRACE_DAYS)",
        ],
        cwd=ROOT,
        env=base_env(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )

    assert read.stdout.strip() == "30"
    for template in (".env.example", ".env.production.example"):
        lines = (ROOT / template).read_text().splitlines()
        assert "PULSE_GRACE_DAYS=30" in lines, template


@pytest.mark.parametrize("process", PROCESSES)
def test_starts_with_both_thresholds_at_the_largest_allowed_value(run, process):
    outcome = run(process, PULSE_FAIL_THRESHOLD="7", PULSE_OK_THRESHOLD="7")

    assert outcome.started, outcome.output


@pytest.mark.parametrize("process", PROCESSES)
@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        (
            "PULSE_FAIL_THRESHOLD",
            "8",
            "(pulse.E014) PULSE_FAIL_THRESHOLD=8 is more checks than "
            "PULSE_RAW_CHECK_DAYS=7 days safely keep",
        ),
        (
            "PULSE_OK_THRESHOLD",
            "8",
            "(pulse.E014) PULSE_OK_THRESHOLD=8 is more checks than "
            "PULSE_RAW_CHECK_DAYS=7 days safely keep",
        ),
        (
            "PULSE_FAIL_THRESHOLD",
            "11",
            "(pulse.E001) PULSE_FAIL_THRESHOLD=11 must be between 1 and 10.",
        ),
        (
            "PULSE_SIGNUP",
            "maybe",
            "(pulse.E024) PULSE_SIGNUP='maybe' must be closed or open.",
        ),
        (
            "WEB_CONCURRENCY",
            "0",
            "(pulse.E046) WEB_CONCURRENCY=0 must be between 1 and 50.",
        ),
    ],
    ids=[
        "fail-threshold",
        "ok-threshold",
        "threshold-above-10",
        "signup-mode",
        "no-api-process",
    ],
)
def test_refuses_to_start_with_a_setting_out_of_bounds(
    run, process, setting, value, message
):
    # The worker too is given the unreachable Redis: it must stop before the broker.
    outcome = run(
        process, CELERY_BROKER_URL=f"redis://{NOWHERE}:9/0", **{setting: value}
    )

    assert not outcome.started, outcome.output
    assert outcome.returncode != 0
    assert message in outcome.output


@pytest.mark.parametrize("process", PROCESSES)
def test_starts_with_the_retired_alert_settings_and_warns(run, process):
    """Alerts go to destinations: a rollback's .env, with the single receiver's
    variables still in it, starts this release too."""
    outcome = run(
        process,
        PULSE_WEBHOOK_URL="https://receiver.invalid/webhook",
        PULSE_WEBHOOK_SECRET="start-checks-test",
        PULSE_WEBHOOK_TIMEOUT_S="5",
        PULSE_ALERT_MAX_ATTEMPTS="5",
    )

    assert outcome.started, outcome.output
    assert (
        "(pulse.W002) PULSE_WEBHOOK_TIMEOUT_S is no longer read; set "
        "PULSE_DELIVERY_TIMEOUT_S." in outcome.output
    )
    assert (
        "(pulse.W003) PULSE_ALERT_MAX_ATTEMPTS is no longer read; set "
        "PULSE_DELIVERY_RETRY_MINUTES." in outcome.output
    )
    assert (
        "(pulse.I001) PULSE_WEBHOOK_URL is no longer read: alerts go to each "
        "organization's destinations." in outcome.output
    )


UPGRADE_KEEPS = {
    "PULSE_WEBHOOK_URL": "https://receiver.invalid/webhook",
    "PULSE_WEBHOOK_SECRET": "start-checks-test",
}
UPGRADE_REMOVES = {"PULSE_WEBHOOK_TIMEOUT_S": "5", "PULSE_ALERT_MAX_ATTEMPTS": "5"}


def deploy_check(tmp_path: Path, **values: str) -> subprocess.CompletedProcess[str]:
    """`make deploy-check`'s command, on a production .env as DEPLOY.md fills it."""
    env = base_env(tmp_path) | {
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(50),
        "PULSE_HTTPS": "true",
        **values,
    }
    return subprocess.run(
        [sys.executable, "manage.py", "check", "--deploy", "--fail-level", "WARNING"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=START_TIMEOUT_S,
    )


def test_the_upgrade_from_v0_2_0_passes_deploy_check_with_the_lines_it_keeps(
    tmp_path,
):
    """README's upgrade note: keep the URL and secret, remove the other two."""
    checked = deploy_check(tmp_path, **UPGRADE_KEEPS)

    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "(pulse.I001)" in checked.stderr
    assert "System check identified 1 issue (2 silenced)." in checked.stderr


def test_deploy_check_fails_while_the_lines_the_upgrade_removes_are_kept(tmp_path):
    checked = deploy_check(tmp_path, **UPGRADE_KEEPS, **UPGRADE_REMOVES)

    assert checked.returncode == 1
    assert "(pulse.W002)" in checked.stderr and "(pulse.W003)" in checked.stderr
