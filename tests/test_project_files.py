"""Values written in two places that have to agree. Each test names the pair."""

import re
import runpy
import shelve
import shlex
import subprocess
import tomllib
from os.path import normpath
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.system_checks import MAX_DELIVERY_TIMEOUT_S
from monitors.tasks import CHECK_TIME_LIMIT_S, TICK_TIME_LIMIT_S
from notifications.deliveries import attempt_time_limit_s
from tests.test_supply_chain import ComposeLoader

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


def test_deliveries_get_longer_to_stop_than_an_attempt_may_run_at_most():
    """The longest is a mail's, at the largest PULSE_DELIVERY_TIMEOUT_S."""
    longest = max(
        attempt_time_limit_s(kind, MAX_DELIVERY_TIMEOUT_S)
        for kind in ("webhook", "slack", "email")
    )

    assert stop_grace_seconds("deliveries") > longest


def test_deliveries_take_their_queue_only_and_the_worker_takes_the_default():
    deliveries = shlex.split(compose_service("deliveries")["command"])
    worker = shlex.split(compose_service("worker")["command"])

    assert deliveries[deliveries.index("-Q") + 1] == "deliveries"
    assert "-Q" not in worker


def test_the_scheduler_gets_longer_to_stop_than_a_tick_may_run():
    assert stop_grace_seconds("scheduler") > TICK_TIME_LIMIT_S


def test_the_scheduler_takes_its_queue_alone_one_tick_at_a_time():
    """The worker consumes the default queue only: a stopped scheduler stops the ticks."""
    scheduler = shlex.split(compose_service("scheduler")["command"])
    worker = shlex.split(compose_service("worker")["command"])

    assert scheduler[scheduler.index("-Q") + 1] == "scheduler"
    assert scheduler[scheduler.index("--concurrency") + 1] == "1"
    assert "-Q" not in worker


def test_development_runs_every_pulse_process_from_the_mounted_checkout():
    """Without it a service runs the code baked into its image, not the edited one."""
    override = load("compose.override.yaml")["services"]

    for name in ("api", "worker", "deliveries", "scheduler", "beat"):
        assert override[name]["build"] == {"target": "dev"}, name
        assert override[name]["volumes"] == [".:/app"], name


def test_the_scheduler_never_reaches_a_monitored_target():
    """The tick only reads and queues: it stays off pulse-targets (docs/adr/0058)."""
    assert compose_service("scheduler").get("networks", ["default"]) == ["default"]
    assert "networks" not in overlay()["scheduler"]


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


PULSE_SERVICES = [
    "api",
    "worker",
    "deliveries",
    "scheduler",
    "beat",
    "redis",
    "postgres",
    "backup",
    "proxy",
]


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
    demo = {
        name
        for name, service in services.items()
        if "profiles" in service and name != "proxy"
    }

    assert demo == {"catcher", "flaky", "mailpit"}
    for name in demo:
        assert services[name]["profiles"] == ["demo"]
        assert "restart" not in services[name], name


def test_make_starts_the_demo_services_in_development():
    """`make up` and `make demo-ready` keep working with an .env older than the profile."""
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(r"^DEV\s+:= docker compose --profile demo$", makefile, re.M)


def test_make_down_stops_the_proxy_on_a_release_host():
    """A --profile on the command line replaces .env's COMPOSE_PROFILES=proxy."""
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(
        r"^DOWN\s+:= \$\(STACK\) --profile demo --profile proxy down$", makefile, re.M
    )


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


def test_the_api_workers_and_beat_have_health_checks_that_wait_for_their_start():
    for name in ("api", "worker", "deliveries", "scheduler", "beat"):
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
    for name in ("worker", "deliveries", "scheduler"):
        probe = " ".join(compose_service(name)["healthcheck"]["test"])

        assert "inspect ping --destination celery@$$HOSTNAME" in probe, name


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


def test_postgres_has_more_shared_memory_than_dockers_64_mb():
    """Its statistics grow with every organization, and a full /dev/shm crashes it
    (docs/adr/0053, amended 2026-12-26)."""
    assert compose_service("postgres")["shm_size"] == "256m"
    assert "shm_size" not in overlay().get("postgres", {})


RELEASED = {
    "api": "pulse",
    "worker": "pulse",
    "deliveries": "pulse",
    "scheduler": "pulse",
    "beat": "pulse",
    "backup": "pulse-backup",
}
RELEASE_TAG = "${PULSE_VERSION:?set PULSE_VERSION to a released tag, such as v0.3.0}"
VERIFIED = "{}:?use make, or deploy/release compose in place of docker compose (docs/DEPLOY.md)}}"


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
    for name in RELEASED:
        assert services[name]["build"] == "null", f"{name}: `build: !reset null`"
    for name in ("api", "worker", "deliveries", "scheduler", "beat"):
        assert services[name]["image"] == (
            f"${VERIFIED.format('{PULSE_IMAGE')}:{RELEASE_TAG}"
            f"@${VERIFIED.format('{PULSE_DIGEST')}"
        )


def test_the_backup_image_follows_the_release_unless_named():
    """PULSE_BACKUP_VERSION only for a rollback to a release without pulse-backup."""
    assert overlay()["backup"]["image"] == (
        f"${VERIFIED.format('{PULSE_BACKUP_IMAGE')}"
        f":${{PULSE_BACKUP_VERSION:-{RELEASE_TAG}}}"
        f"@${VERIFIED.format('{PULSE_BACKUP_DIGEST')}"
    )


# A transfer of the repository changes no file: each release's record names its images
# (docs/adr/0053, amended 2026-12-18). Tests may name the example owners; the one other
# file is a dated record of where v0.2.0 was published.
OWNER_PATH = re.compile(
    r"(?i)(?:ghcr\.io|github\.com)[/:]([a-z0-9][a-z0-9-]*)/pulse(?:-backup)?\b"
)
EXAMPLE_OWNERS = {"acme", "globex"}
HISTORY = {"deploy/releases-without-metadata.txt"}


def owner_paths(name: str, text: str) -> list[str]:
    return [
        f"{name}:{number}: {found[0]}"
        for number, line in enumerate(text.splitlines(), start=1)
        for found in OWNER_PATH.finditer(line)
        if not (name.startswith("tests/") and found[1] in EXAMPLE_OWNERS)
    ]


def tracked_files() -> list[str]:
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout: CI's pytest runs in one")
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return [name for name in listed.stdout.split("\0") if name]


def test_no_file_names_the_repositorys_owner():
    found = []
    for name in tracked_files():
        path = ROOT / name
        if name in HISTORY or not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        found += owner_paths(name, text)

    assert found == []


# Written with {SOMEONE} so this file passes the guard itself.
SOMEONE = "somebody"


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("README.md", f"git clone https://github.com/{SOMEONE}/pulse.git"),
        (
            "docs/DEPLOY.md",
            f"docker pull ghcr.io/{SOMEONE.title()}/pulse-backup:v0.3.0",
        ),
        (".github/workflows/ci.yml", f"base=ghcr.io/{SOMEONE}/pulse:$TAG"),
        ("deploy/release", f"origin git@github.com:{SOMEONE}/pulse.git"),
        ("tests/test_x.py", f"ghcr.io/{SOMEONE}/pulse"),
        ("docs/x.md", "ghcr.io/acme/pulse"),
    ],
)
def test_the_owner_guard_catches_any_owner_outside_the_examples(name, line):
    assert owner_paths(name, line) != []


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("README.md", "git clone https://github.com/<owner>/pulse.git"),
        (".github/workflows/release.yml", 'pulse=ghcr.io/${GITHUB_REPOSITORY,,}"'),
        ("tests/test_x.py", "https://github.com/acme/pulse.git ghcr.io/globex/pulse"),
        ("docs/x.md", "https://github.com/acme/other"),
    ],
)
def test_the_owner_guard_leaves_placeholders_and_the_examples_in_tests(name, line):
    assert owner_paths(name, line) == []


IN_BACKTICKS = re.compile(r"`([^`]+)`")
# In a command or before `::test` and `:12` too; not in a URL, an absolute path or a pattern.
FILE_PATH = re.compile(
    r"(?<![\w./<>*{}~$:@-])((?:[\w.-]+/)+[\w.-]*\w\.\w+)(?![\w/*<{])"
)
# Decision records and designs name the files of their day.
DATED = ("docs/adr/", "docs/design/")
NOT_IN_THE_REPOSITORY = {
    # README's example of a link in an upgrade guide, written from docs/upgrade/.
    "../DEPLOY.md",
    # The security review's map names it as sensitive the day someone adds it.
    ".claude/settings.json",
    # Planned (docs/adr/0064).
    "docs/API.md",
    "docs/BACKUPS.md",
    "docs/HEALTH.md",
    "docs/RELEASES.md",
    # Files of the library django-health-check (DEBUGGING.md).
    "health_check/contrib/redis.py",
    "health_check/views.py",
    # SECURITY.md section 2 still names this removed test.
    "tests/monitors/test_assigned_to_another_member.py",
}


def missing_paths(document: str, text: str, files: set[str]) -> list[str]:
    """Paths in backticks, from the root or a folder the document is in, that name no file."""
    suffixes = {Path(name).suffix for name in files}
    return [
        f"{document}:{number}: {path}"
        for number, line in enumerate(text.splitlines(), start=1)
        for span in IN_BACKTICKS.findall(line)
        for path in FILE_PATH.findall(span)
        if Path(path).suffix in suffixes
        and path not in NOT_IN_THE_REPOSITORY
        and not files & {normpath(folder / path) for folder in Path(document).parents}
    ]


def test_every_file_a_document_names_exists():
    """Links and headings: .github/check-links."""
    files = set(tracked_files())
    documents = [
        name for name in files if name.endswith(".md") and not name.startswith(DATED)
    ]

    assert documents
    assert [
        missing
        for name in sorted(documents)
        for missing in missing_paths(name, (ROOT / name).read_text(), files)
    ] == []


@pytest.mark.parametrize(
    ("line", "missing"),
    [
        ("`core/db.py`, `references/data.md` and `../other/SKILL.md`", []),
        ("`core/gone.py`", ["core/gone.py"]),
        ("`references/gone.md`", ["references/gone.md"]),
        ("`../other/gone.md`", ["../other/gone.md"]),
        ("`gone/db.py`, its whole folder removed", ["gone/db.py"]),
        ("`core/gone.py::test_x` or `core/gone.py:12`", ["core/gone.py"] * 2),
        ("`pytest core/db.py core/gone.py -x`", ["core/gone.py"]),
        ("`core/db.connect`, `<app>/gone.py`, `*/gone.py`, `core/*.py`", []),
        ("`https://a.example/b/gone.py`, `/srv/b/gone.py`, `$DIR/b/gone.py`", []),
    ],
)
def test_the_path_guard_reads_files_and_nothing_else(line, missing):
    files = {"core/db.py", "other/SKILL.md", "skill/references/data.md"}

    assert missing_paths("skill/SKILL.md", line, files) == [
        f"skill/SKILL.md:1: {path}" for path in missing
    ]


MEMORY = re.compile(r"\$\{(?P<name>PULSE_[A-Z]+_MEMORY):-(?P<default>\d+[mg])\}")


def test_every_production_service_but_postgres_has_a_memory_limit():
    """A runaway process is killed before the host's OOM killer picks Postgres (docs/adr/0053).

    A service added to compose.yaml outside the demo profile fails here until it has one."""
    production = {
        name
        for name, service in load("compose.yaml")["services"].items()
        if service.get("profiles", ["proxy"]) == ["proxy"]
    }
    limits = {
        name: service.get("deploy", {}).get("resources", {}).get("limits", {})
        for name, service in overlay().items()
    }

    assert production - {"postgres"} == {
        "api",
        "worker",
        "deliveries",
        "scheduler",
        "beat",
        "redis",
        "backup",
        "proxy",
    }
    assert "deploy" not in overlay().get("postgres", {})
    for name in production - {"postgres"}:
        assert set(limits[name]) == {"memory"}, f"{name}: a memory limit, no CPU limit"
        match = MEMORY.fullmatch(limits[name]["memory"])
        assert match, f"{name}: ${{PULSE_<SERVICE>_MEMORY:-<default>}}"
        assert match["name"] == f"PULSE_{name.upper()}_MEMORY"
        assert f"{match['name']}=" in (ROOT / ".env.production.example").read_text()


def test_a_release_pins_the_workers_concurrency_and_changes_nothing_else():
    """Celery's default is the host's CPU count, which a memory limit would not follow."""
    command = overlay()["worker"]["command"]
    base = compose_service("worker")["command"]

    assert re.fullmatch(
        re.escape(base) + r" --concurrency \$\{PULSE_WORKER_CONCURRENCY:-\d+\}", command
    )


def test_a_release_keeps_api_and_worker_off_the_targets_network():
    """Production's private-host allow-list is empty: pulse-targets would only open api:8000 to it."""
    services = overlay()

    assert services["api"]["networks"] == ["default", "edge"]
    assert services["worker"]["networks"] == ["default"]
    text = (ROOT / "compose.release.yaml").read_text()
    assert "!override [default, edge]" in text
    assert "!override [default]" in text


def test_the_proxy_reaches_the_api_and_nothing_else():
    """A compromised proxy finds no Redis or Postgres on its network."""
    base = load("compose.yaml")
    on_edge = {
        name
        for name, service in base["services"].items()
        if "edge" in service.get("networks", [])
    } | {
        name
        for name, service in overlay().items()
        if "edge" in service.get("networks", [])
    }

    assert on_edge == {"proxy", "api"}
    assert base["networks"]["edge"] is None, "a plain network of the project"


def test_the_proxy_runs_only_in_its_profile_with_its_config_and_certificates():
    proxy = compose_service("proxy")

    assert proxy["profiles"] == ["proxy"]
    # IPv4 only: an IPv6 client would reach Caddy as the gateway's address.
    assert proxy["ports"] == [
        "0.0.0.0:${PULSE_PROXY_HTTP_PORT:-80}:80",
        "0.0.0.0:${PULSE_PROXY_HTTPS_PORT:-443}:443",
    ]
    assert proxy["volumes"] == [
        "./deploy/Caddyfile:/etc/caddy/Caddyfile:ro",
        "caddydata:/data",
    ]
    assert proxy["networks"] == ["edge"]
    assert "caddydata" in load("compose.yaml")["volumes"]
    assert proxy["environment"] == {
        "PULSE_DOMAIN": "${PULSE_DOMAIN:-}",
        "PULSE_PROXY_TLS": "${PULSE_PROXY_TLS:-}",
    }


def test_the_proxy_trusts_no_forwarded_header_from_its_clients():
    """Without trusted_proxies, Caddy replaces a client's X-Forwarded-For and -Proto."""
    caddyfile = "\n".join(
        line
        for line in (ROOT / "deploy" / "Caddyfile").read_text().splitlines()
        if not line.lstrip().startswith("#")
    )

    assert "trusted_proxies" not in caddyfile
    assert "header_up" not in caddyfile
    assert "reverse_proxy api:8000" in caddyfile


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


# Read by Compose on a production host only (compose.release.yaml, the proxy): Django
# never sees them, so development has none of them.
PRODUCTION_ONLY = {
    "PULSE_VERSION",
    "PULSE_REGISTRY",
    "PULSE_DOMAIN",
    "PULSE_PROXY_TLS",
    "PULSE_PROXY_HTTP_PORT",
    "PULSE_PROXY_HTTPS_PORT",
    "PULSE_API_MEMORY",
    "PULSE_WORKER_MEMORY",
    "PULSE_DELIVERIES_MEMORY",
    "PULSE_SCHEDULER_MEMORY",
    "PULSE_BEAT_MEMORY",
    "PULSE_REDIS_MEMORY",
    "PULSE_BACKUP_MEMORY",
    "PULSE_PROXY_MEMORY",
    "PULSE_WORKER_CONCURRENCY",
}


def test_the_production_template_names_every_variable_development_has():
    """A variable added to .env.example and forgotten here takes its default in production."""
    demo_only = {"COMPOSE_PROFILES", "CATCHER_REPLAY_WINDOW_S"}
    development = set(env_file(".env.example")) - demo_only
    production = set(env_file(".env.production.example")) - PRODUCTION_ONLY

    assert production == development


def test_the_production_template_starts_nothing_until_its_secrets_are_set():
    """Blank is unset: api, worker and beat stop naming it; `change-me` would start."""
    production = env_file(".env.production.example")
    blank = [
        "DJANGO_SECRET_KEY",
        "PULSE_JWT_SECRET",
        "PULSE_SECRETS_KEY",
        "POSTGRES_PASSWORD",
    ]

    assert {name: production[name] for name in blank} == dict.fromkeys(blank, "")


def test_the_production_template_is_a_production_one():
    production = env_file(".env.production.example")

    assert production["DJANGO_DEBUG"] == "false"
    # Shared by every organization: a client could probe whatever is on it (SECURITY.md 3).
    assert production["PULSE_ALLOWED_PRIVATE_HOSTS"] == ""
    assert production["PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS"] == ""
    assert production["PULSE_HTTPS"] == "true"
    assert production["PULSE_NUM_PROXIES"] == "1"
    # What Docker's health check of the api sends as its Host.
    assert "localhost" in production["DJANGO_ALLOWED_HOSTS"].split(",")
    # Never the demo targets (catcher and flaky would run). The proxy is the
    # operator's choice: offered, off.
    assert "COMPOSE_PROFILES" not in production
    template = (ROOT / ".env.production.example").read_text()
    assert re.search(r"^# COMPOSE_PROFILES=proxy$", template, re.M)
    assert production["PULSE_DOMAIN"] == production["PULSE_PROXY_TLS"] == ""
    # ACME and Caddy's HTTP-to-HTTPS redirect assume the standard ports.
    assert production["PULSE_PROXY_HTTP_PORT"] == "80"
    assert production["PULSE_PROXY_HTTPS_PORT"] == "443"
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


def test_every_container_log_has_an_end():
    """Docker's default driver on most hosts, json-file, never deletes a line. No
    options: the ones of `local` would stop a host that names another driver."""
    services = load("compose.yaml")["services"]

    assert {name: service.get("logging") for name, service in services.items()} == (
        dict.fromkeys(services, {"driver": "${PULSE_LOG_DRIVER:-local}"})
    )


@pytest.mark.parametrize("name", ["compose.override.yaml", "compose.release.yaml"])
def test_no_overlay_changes_where_logs_go(name):
    overlay = yaml.load((ROOT / name).read_text(), ComposeLoader)["services"]

    assert [name for name, service in overlay.items() if "logging" in service] == []


def test_the_backup_service_never_receives_the_secrets_key():
    """A dump and the key that opens its secrets are kept apart (docs/adr/0046)."""
    backup = compose_service("backup")
    environment = backup.get("environment", {})
    names = environment if isinstance(environment, list) else list(environment)

    assert not [name for name in names if "SECRETS" in str(name)]
    assert backup.get("env_file") == [{"path": ".env.backup", "required": False}]


OFFSITE_VARIABLES = re.compile(r"PULSE_BACKUP_OFFSITE_\w+")


def test_only_the_backup_service_reads_the_off_site_secrets():
    """.env.backup holds the means to read every copy and hide it: never api, worker or
    beat, which fetch customers' URLs (docs/adr/0052-offsite-backups.md)."""
    services = load("compose.yaml")["services"]
    readers = {
        name
        for name, service in services.items()
        for entry in service.get("env_file") or []
        if (entry["path"] if isinstance(entry, dict) else entry) == ".env.backup"
    }

    assert readers == {"backup"}
    assert {"path": ".env.backup", "required": False} in services["backup"]["env_file"]


def test_the_backup_service_has_a_hostname_of_its_own():
    """Each copy runs restic unlock, which removes a lock as stale when its process
    is gone on the same host: a hostname shared with another container or the host
    would let it remove a live one (docs/adr/0052-offsite-backups.md)."""
    for path in sorted(ROOT.glob("compose*.yaml")):
        services = yaml.load(path.read_text(), ComposeLoader).get("services", {})
        backup = services.get("backup") or {}
        name = path.name
        assert "hostname" not in backup, name
        assert backup.get("network_mode") is None, name
        assert backup.get("uts") is None, name
    for ignore in (".gitignore", ".dockerignore"):
        assert ".env.backup" in (ROOT / ignore).read_text().splitlines()


def test_the_off_site_template_names_only_variables_the_backup_service_reads():
    backup = runpy.run_path(str(ROOT / "backup/backup.py"))
    template = env_file(".env.backup.example")
    shown = set(OFFSITE_VARIABLES.findall((ROOT / ".env.backup.example").read_text()))
    accepted = {
        f"PULSE_BACKUP_OFFSITE_{name}"
        for name in backup["OFFSITE_OWN"] | backup["RESTIC_BACKEND"]
    }

    assert set(template) == {
        "PULSE_BACKUP_OFFSITE_REPOSITORY",
        "PULSE_BACKUP_OFFSITE_PASSWORD",
        "PULSE_BACKUP_OFFSITE_KEEP_DAYS",
    }
    assert set(template.values()) == {""}, "secrets and choices are the operator's"
    assert shown <= accepted
    assert {f"PULSE_BACKUP_OFFSITE_{name}" for name in backup["OFFSITE_OWN"]} <= shown
    for other in (".env.example", ".env.production.example"):
        assert not OFFSITE_VARIABLES.search((ROOT / other).read_text())


def test_the_index_of_decision_records_says_what_each_record_says():
    """ARCHITECTURE.md, "Every record": number, title, and what later replaced a part."""
    rows = []
    for path in sorted((ROOT / "docs/adr").glob("*.md")):
        text = path.read_text()
        number = path.name[:4]
        title = text.partition("\n")[0].removeprefix(f"# {int(number)}. ")
        status = re.search(r"^- Status: (\w+)", text, re.M)
        assert status, f"{path.name} has no status"
        replaced = r"^ *> Replaced on [\d-]+ by \[ADR (\d{4})\]"
        by = re.findall(replaced, text, re.M)
        assert len(by) == text.count("> Replaced"), (
            f"{path.name}: a note in another form"
        )
        note = f"; replaced in part by {', '.join(sorted(set(by)))}" if by else ""
        rows.append(
            f"| [{number}](docs/adr/{path.name}) | {title} "
            f"| {status[1].capitalize()}{note} |"
        )

    index = re.findall(
        r"^\| \[\d{4}\]\(docs/adr/.*$", (ROOT / "ARCHITECTURE.md").read_text(), re.M
    )

    assert index == rows
