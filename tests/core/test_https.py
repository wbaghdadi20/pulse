"""Behind a TLS proxy (PULSE_HTTPS): plain HTTP is redirected, HTTPS answers carry HSTS.

The proxy says a request came over HTTPS with X-Forwarded-Proto; the health probes
call the api directly over HTTP and are never redirected (docs/adr/0042).
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from django.test import Client

from tests.conftest import TenantClient, create_monitor
from tests.test_start_checks import ROOT, base_env

YEAR_S = 31_536_000

HTTPS_SETTINGS = {
    "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https"),
    "SECURE_SSL_REDIRECT": True,
    "SECURE_REDIRECT_EXEMPT": [
        r"^(health|ready|ready/pipeline|ready/backups|metrics)\Z"
    ],
    "SECURE_HSTS_SECONDS": YEAR_S,
    "CSRF_COOKIE_SECURE": True,
}


@pytest.fixture
def https(settings) -> None:
    for name, value in HTTPS_SETTINGS.items():
        setattr(settings, name, value)


@pytest.mark.parametrize("slug", ["acme", "no-such-organization"])
def test_plain_http_is_redirected_to_the_same_url_in_https(https, acme, slug):
    """Before the tenant lookup: an unknown slug is redirected like a real one."""
    response = TenantClient(slug).get(f"/t/{slug}/status")

    assert response.status_code == 301
    assert response["Location"] == f"https://testserver/t/{slug}/status"


def test_https_through_the_proxy_answers_with_hsts(https, acme):
    response = TenantClient().get("/t/acme/status", HTTP_X_FORWARDED_PROTO="https")

    assert response.status_code == 200
    assert response["Strict-Transport-Security"] == f"max-age={YEAR_S}"


def test_hsts_of_zero_seconds_sends_no_header(https, settings, acme):
    settings.SECURE_HSTS_SECONDS = 0

    response = TenantClient().get("/t/acme/status", HTTP_X_FORWARDED_PROTO="https")

    assert "Strict-Transport-Security" not in response


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path", ["/health", "/ready", "/ready/pipeline", "/ready/backups"]
)
def test_the_health_probes_answer_over_plain_http(https, anon, path):
    """Docker's probe, a monitor of /ready and Pulse's self-watch on /ready/pipeline
    and /ready/backups call the api directly, over HTTP."""
    response = anon.get(path)

    assert response.status_code == 200


def test_a_scraper_reaches_the_metrics_over_plain_http(https, anon, settings):
    """It calls the api directly, inside the installation's network."""
    settings.PULSE_METRICS_TOKEN = "m" * 32

    assert anon.get("/metrics").status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/healthz",
        "/t/acme/ready",
        "/health/",
        "/ready/pipeline/",
        "/ready/pipelines",
        "/ready/backup",
        "/metrics/",
        "/t/acme/metrics",
    ],
)
def test_only_the_exact_probe_paths_are_exempt(https, anon, path):
    assert anon.get(path).status_code == 301


@pytest.mark.parametrize(
    "path",
    [
        "/health%0A",
        "/ready%0A",
        "/ready/pipeline%0A",
        "/ready/backups%0A",
        "/metrics%0A",
    ],
)
def test_a_probe_path_with_a_trailing_newline_is_not_exempt(https, path):
    """In Python's re, `$` also matches before a final newline."""
    assert Client().get(path).status_code == 301


def test_links_pulse_builds_are_https_through_the_proxy(https, api):
    for name in ("a", "b"):
        create_monitor(name=name)

    page = api.get("/monitors/", {"limit": 1}, HTTP_X_FORWARDED_PROTO="https").json()

    assert page["next"].startswith("https://")


def test_without_pulse_https_nothing_is_redirected_or_pinned(acme):
    response = TenantClient().get("/t/acme/status")

    assert response.status_code == 200
    assert "Strict-Transport-Security" not in response


# --- the settings PULSE_HTTPS sets ----------------------------------------------------

SETTINGS_READ = [
    *HTTPS_SETTINGS,
    "SECURE_HSTS_INCLUDE_SUBDOMAINS",
    "SECURE_HSTS_PRELOAD",
]


def settings_with(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """config.settings imported in a process of its own, with only these variables."""
    script = (
        "import json, django; django.setup(); from django.conf import settings; "
        f"print(json.dumps({{n: getattr(settings, n) for n in {SETTINGS_READ!r}}}))"
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={
            **base_env(tmp_path),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def read(process: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert process.returncode == 0, process.stderr
    values: dict[str, Any] = json.loads(process.stdout)
    return values


def test_pulse_https_sets_what_a_proxy_in_front_needs(tmp_path):
    values = read(settings_with(tmp_path, PULSE_HTTPS="true"))

    assert values == {
        "SECURE_PROXY_SSL_HEADER": ["HTTP_X_FORWARDED_PROTO", "https"],
        "SECURE_SSL_REDIRECT": True,
        "SECURE_REDIRECT_EXEMPT": [
            r"^(health|ready|ready/pipeline|ready/backups|metrics)\Z"
        ],
        "SECURE_HSTS_SECONDS": YEAR_S,
        "CSRF_COOKIE_SECURE": True,
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": False,
        "SECURE_HSTS_PRELOAD": False,
    }


def test_pulse_https_takes_the_hsts_seconds_from_the_environment(tmp_path):
    values = read(
        settings_with(tmp_path, PULSE_HTTPS="true", PULSE_HSTS_SECONDS="3600")
    )

    assert values["SECURE_HSTS_SECONDS"] == 3600


def test_without_pulse_https_djangos_defaults_stay(tmp_path):
    values = read(settings_with(tmp_path, PULSE_HSTS_SECONDS="3600"))

    assert values == {
        "SECURE_PROXY_SSL_HEADER": None,
        "SECURE_SSL_REDIRECT": False,
        "SECURE_REDIRECT_EXEMPT": [],
        "SECURE_HSTS_SECONDS": 0,
        "CSRF_COOKIE_SECURE": False,
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": False,
        "SECURE_HSTS_PRELOAD": False,
    }


def test_a_pulse_https_that_is_not_a_boolean_is_refused_naming_it(tmp_path):
    process = settings_with(tmp_path, PULSE_HTTPS="maybe")

    assert process.returncode != 0
    assert (
        "PULSE_HTTPS='maybe' is not a boolean; use true/false or 1/0" in process.stderr
    )
