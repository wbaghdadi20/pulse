"""Values written in two places that have to agree. Each test names the pair."""

import re
import runpy
import shelve
import shlex
import tomllib
from pathlib import Path
from typing import Any

import yaml

from monitors.tasks import CHECK_TIME_LIMIT_S

ROOT = Path(__file__).resolve().parent.parent


def load(name: str) -> Any:
    return yaml.safe_load((ROOT / name).read_text())


def stop_grace_seconds(service: str) -> int:
    written = load("compose.yaml")["services"][service]["stop_grace_period"]
    match = re.fullmatch(r"(\d+)s", written)
    assert match, f"{service}: stop_grace_period {written!r} is not whole seconds"
    return int(match[1])


def test_the_worker_gets_longer_to_stop_than_a_check_may_run():
    """Shorter, and `docker compose stop` kills a check that Celery was letting finish."""
    assert stop_grace_seconds("worker") > CHECK_TIME_LIMIT_S


def test_the_api_gets_longer_to_stop_than_gunicorn_waits_for_requests():
    gunicorn = runpy.run_path(str(ROOT / "gunicorn.conf.py"))

    assert stop_grace_seconds("api") > gunicorn["graceful_timeout"]


def test_ci_lints_with_the_ruff_version_the_pre_commit_hook_runs():
    (hook,) = [
        repo
        for repo in load(".pre-commit-config.yaml")["repos"]
        if repo["repo"].endswith("/ruff-pre-commit")
    ]
    pins = (ROOT / "requirements-dev.txt").read_text().split()

    assert f"ruff=={hook['rev'].removeprefix('v')}" in pins


def pyproject() -> Any:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def packages() -> set[str]:
    return {path.parent.name for path in ROOT.glob("*/__init__.py")}


def test_mypy_checks_every_package():
    """Missing from `files`, a package's modules that nothing imports are never checked."""
    checked = set(pyproject()["tool"]["mypy"]["files"])

    assert packages() - checked == set()


def test_ruff_sorts_every_package_as_first_party():
    first_party = set(pyproject()["tool"]["ruff"]["lint"]["isort"]["known-first-party"])

    assert packages() - first_party == set()


PULSE_SERVICES = ["api", "worker", "beat", "redis", "postgres", "backup"]


def compose_service(service: str) -> dict[str, Any]:
    found: dict[str, Any] = load("compose.yaml")["services"][service]
    return found


def test_every_pulse_service_restarts_unless_stopped():
    """Back after a crash or a reboot; down after `docker compose stop` (ADR 0042)."""
    policies = {name: compose_service(name).get("restart") for name in PULSE_SERVICES}

    assert policies == dict.fromkeys(PULSE_SERVICES, "unless-stopped")


def test_the_demo_services_run_only_in_the_demo_profile():
    """catcher, flaky and mailpit are development targets: a production host never
    starts them."""
    services = load("compose.yaml")["services"]
    demo = {name for name, service in services.items() if "profiles" in service}

    assert demo == {"catcher", "flaky", "mailpit"}
    for name in demo:
        assert services[name]["profiles"] == ["demo"]
        assert "restart" not in services[name], name


def test_make_starts_the_demo_services_in_development():
    """`make up` and `make demo-ready` keep working with an .env older than the profile."""
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(r"^DEV\s+:= docker compose --profile demo$", makefile, re.M)


def test_the_api_is_published_on_the_hosts_loopback_only():
    """Behind the proxy, whoever reaches gunicorn directly could forge X-Forwarded-*."""
    assert compose_service("api")["ports"] == ["127.0.0.1:8100:8000"]


def test_mailpits_page_is_on_the_hosts_loopback_only_and_its_smtp_unpublished():
    """Every message of development is readable there, without a login."""
    assert compose_service("mailpit")["ports"] == ["127.0.0.1:8025:8025"]


def test_development_mail_goes_to_mailpit():
    development = env_file(".env.example")

    assert (development["PULSE_EMAIL_HOST"], development["PULSE_EMAIL_PORT"]) == (
        "mailpit",
        "1025",
    )


def test_the_api_worker_and_beat_have_health_checks_that_wait_for_their_start():
    for name in ("api", "worker", "beat"):
        healthcheck = compose_service(name).get("healthcheck")

        assert healthcheck, name
        assert "start_period" in healthcheck, name


def test_the_apis_health_check_asks_health_never_ready():
    """/ready asks Postgres: a database blip must not mark the api dead (ADR 0018)."""
    probe = " ".join(compose_service("api")["healthcheck"]["test"])

    assert "http://localhost:8000/health'" in probe
    assert "/ready" not in probe


def test_the_workers_health_check_pings_its_own_node():
    """With several workers, one stuck worker must not pass on another's answer."""
    probe = " ".join(compose_service("worker")["healthcheck"]["test"])

    assert "inspect ping --destination celery@$$HOSTNAME" in probe


def test_beats_health_check_reads_every_file_of_the_schedule_beat_writes():
    """Its syncs land in the SQLite WAL file next to it; the main file can stay old."""
    probe = " ".join(compose_service("beat")["healthcheck"]["test"])
    schedule = shlex.split(compose_service("beat")["command"])

    assert f"glob.glob('{schedule[schedule.index('--schedule') + 1]}*')" in probe


def test_every_file_of_beats_schedule_starts_with_its_name(tmp_path):
    """What the probe's pattern relies on. Celery keeps the schedule in a shelve."""
    schedule = tmp_path / "celerybeat-schedule"
    with shelve.open(str(schedule), writeback=True) as stored:
        stored["entries"] = {}
        stored.sync()
        written = [path.name for path in tmp_path.iterdir()]

    assert written
    assert [name for name in written if not name.startswith(schedule.name)] == []


def test_redis_keeps_its_queue_in_a_named_volume_with_an_append_only_file():
    """Queued and retrying alerts outlive a crash, a recreate and `down` (ADR 0042)."""
    redis = compose_service("redis")

    assert redis["command"] == ["redis-server", "--appendonly", "yes"]
    assert redis["volumes"] == ["redisdata:/data"]
    assert "redisdata" in load("compose.yaml")["volumes"]


RELEASED = {
    "api": "pulse",
    "worker": "pulse",
    "beat": "pulse",
    "backup": "pulse-backup",
}
REGISTRY = "${PULSE_REGISTRY:-ghcr.io/wbaghdadi20}/"
RELEASE_TAG = "${PULSE_VERSION:?set PULSE_VERSION to a released tag, such as v0.3.0}"


def overlay() -> dict[str, Any]:
    from tests.test_supply_chain import ComposeLoader

    services: dict[str, Any] = yaml.load(
        (ROOT / "compose.release.yaml").read_text(), ComposeLoader
    )["services"]
    return services


def test_a_release_pulls_every_image_pulse_builds_and_builds_none():
    """What runs is what CI tested: nothing of Pulse's is built on the host (docs/adr/0053)."""
    services = overlay()
    built = {
        name
        for name, service in load("compose.yaml")["services"].items()
        if "build" in service and "profiles" not in service
    }

    assert built == set(RELEASED)
    for name, image in RELEASED.items():
        assert services[name]["build"] == "null", f"{name}: `build: !reset null`"
        assert services[name]["image"].startswith(f"{REGISTRY}{image}:"), name
    for name in ("api", "worker", "beat"):
        assert services[name]["image"] == f"{REGISTRY}pulse:{RELEASE_TAG}"


def test_the_backup_image_follows_the_release_unless_named():
    """PULSE_BACKUP_VERSION only for a rollback to a release without pulse-backup."""
    assert overlay()["backup"]["image"] == (
        f"{REGISTRY}pulse-backup:${{PULSE_BACKUP_VERSION:-{RELEASE_TAG}}}"
    )


def env_file(name: str) -> dict[str, str]:
    """The KEY=value lines of an env file; comments and blank lines left out."""
    values: dict[str, str] = {}
    for line in (ROOT / name).read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_the_load_test_api_starts_with_mail_off():
    """It runs the development .env with DEBUG off, where mail without TLS stops the
    start (pulse.E021)."""
    overrides = load("loadtest/compose.loadtest.yaml")["services"]["api"]["environment"]
    env = env_file(".env.example") | overrides

    assert env["DJANGO_DEBUG"] == "false"
    assert env["PULSE_EMAIL_HOST"] == ""
    assert env["PULSE_EMAIL_SECURITY"] != "none"


def test_the_production_template_names_every_variable_development_has():
    """A variable added to .env.example and forgotten here takes its default in production."""
    development = set(env_file(".env.example")) - {"COMPOSE_PROFILES"}
    production = set(env_file(".env.production.example")) - {"PULSE_VERSION"}

    assert production == development


def test_the_production_template_starts_nothing_until_its_secrets_are_set():
    """Blank is unset: api, worker and beat stop naming it; `change-me` would start."""
    production = env_file(".env.production.example")
    blank = [
        "DJANGO_SECRET_KEY",
        "PULSE_JWT_SECRET",
        "PULSE_SECRETS_KEY",
        "PULSE_WEBHOOK_SECRET",
        "POSTGRES_PASSWORD",
        "PULSE_WEBHOOK_URL",
    ]

    assert {name: production[name] for name in blank} == dict.fromkeys(blank, "")


def test_the_production_template_is_a_production_one():
    production = env_file(".env.production.example")

    assert production["DJANGO_DEBUG"] == "false"
    # Shared by every organization: a client could probe whatever is on it (SECURITY.md 3).
    assert production["PULSE_ALLOWED_PRIVATE_HOSTS"] == ""
    assert production["PULSE_HTTPS"] == "true"
    assert production["PULSE_NUM_PROXIES"] == "1"
    # What Docker's health check of the api sends as its Host.
    assert "localhost" in production["DJANGO_ALLOWED_HOSTS"].split(",")
    assert "COMPOSE_PROFILES" not in production
    # Mail in clear is for the development catcher only (pulse.E021).
    assert production["PULSE_EMAIL_SECURITY"] in {"starttls", "tls"}
    assert production["PULSE_EMAIL_HOST"] != "mailpit"


def test_the_image_copies_every_package_the_app_runs():
    """The runtime stage copies packages one by one; a new app left out of it fails
    only when the image is built."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    runtime = dockerfile.split("FROM base AS runtime", 1)[1]
    copied = set(re.findall(r"^COPY (\w+)/ \1/$", runtime, flags=re.M))

    assert copied == packages() - {"tests"}


def test_the_backup_service_never_receives_the_secrets_key():
    """A dump and the key that opens its secrets are kept apart (docs/adr/0046)."""
    backup = compose_service("backup")
    environment = backup.get("environment", {})
    names = environment if isinstance(environment, list) else list(environment)

    assert not [name for name in names if "SECRETS" in str(name)]
    assert "env_file" not in backup
