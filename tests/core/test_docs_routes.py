"""/schema, /docs and /redoc: public, rate limited, JSON on error, the pages under
their CSP; and the files they load, served from /static/ by WhiteNoise."""

import json
import re
from importlib.metadata import version

import pytest
import yaml
from rest_framework.test import APIClient

from core.docs import REDOC_STYLE_HASHES
from tests.test_project_files import ROOT

pytestmark = pytest.mark.django_db

DOCS = ("/schema", "/docs", "/redoc")
SWAGGER_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; worker-src 'none'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
SWAGGER_FILE = "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js"


def test_the_schema_is_yaml_and_with_format_json_json(anon):
    as_yaml = anon.get("/schema")
    as_json = anon.get("/schema?format=json")

    assert as_yaml.status_code == as_json.status_code == 200
    assert as_yaml["Content-Type"].startswith("application/vnd.oai.openapi")
    assert as_json["Content-Type"].startswith("application/vnd.oai.openapi+json")
    committed = yaml.safe_load((ROOT / "docs" / "openapi.yaml").read_text())
    assert yaml.safe_load(as_yaml.content) == committed
    assert json.loads(as_json.content) == committed


def test_a_client_asking_for_json_gets_json(anon):
    response = anon.get("/schema", HTTP_ACCEPT="application/json")

    assert response["Content-Type"] == "application/json"
    assert json.loads(response.content)["info"]["title"] == "Pulse API"


@pytest.mark.parametrize("token", [None, "not-a-token"])
@pytest.mark.parametrize("path", DOCS)
def test_the_docs_answer_without_a_token_and_with_an_invalid_one(anon, path, token):
    if token:
        anon.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = anon.get(path)

    assert response.status_code == 200
    assert not response.cookies


def test_swagger_ui_runs_no_inline_script_and_loads_pulses_files_only(anon):
    page = anon.get("/docs")
    html = page.content.decode()
    script = anon.get("/docs?script=")

    assert page["Content-Type"].startswith("text/html")
    assert page["Content-Security-Policy"] == SWAGGER_CSP
    assert page["X-Frame-Options"] == "DENY"
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "an inline script"
    assert not re.search(r"<style", html), "an inline style"
    assert set(re.findall(r'(?:src|href)="([^"]+)"', html)) == {
        "/static/drf_spectacular_sidecar/swagger-ui-dist/favicon-32x32.png",
        "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui.css",
        "/static/core/swagger_ui.css",
        SWAGGER_FILE,
        "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-standalone-preset.js",
        "/docs?script=",
    }
    assert script["Content-Type"] == "application/javascript"
    assert not script.cookies, "Pulse sets no cookie"
    assert "csrf" not in script.content.decode().lower()
    assert '"persistAuthorization": false' in script.content.decode()
    assert 'url: "/schema"' in script.content.decode()


def test_redoc_loads_pulses_files_only_with_its_two_inline_styles(anon):
    page = anon.get("/redoc")
    html = page.content.decode()

    assert page["Content-Type"].startswith("text/html")
    assert page["Content-Security-Policy"] == SWAGGER_CSP.replace(
        "style-src 'self'", "style-src 'self' " + " ".join(REDOC_STYLE_HASHES)
    ).replace("worker-src 'none'", "worker-src blob:")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "an inline script"
    assert not re.search(r"<style", html), "an inline style"
    assert set(re.findall(r'(?:src|href)="([^"]+)"', html)) == {
        "/static/core/redoc.css",
        "/static/drf_spectacular_sidecar/redoc/bundles/redoc.standalone.js",
    }
    assert '<redoc spec-url="/schema">' in html


@pytest.mark.usefixtures("one_clock_minute")
def test_the_61st_request_of_a_minute_to_the_docs_is_a_429_in_json(anon, settings):
    """One count with the rest of the API: the schema costs CPU on every call."""
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 60
    codes = [anon.get("/docs").status_code for _ in range(60)]

    assert codes == [200] * 60
    for path in DOCS:
        refused = anon.get(path)
        assert refused.status_code == 429, path
        assert refused["Content-Type"] == "application/json", path
        assert int(refused["Retry-After"]) > 0, path
        assert refused.json()["detail"].startswith("Request was throttled."), path


@pytest.mark.parametrize("path", DOCS)
def test_options_on_the_docs_is_json(anon, path):
    response = anon.options(path)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/json"


def test_a_static_file_is_served_with_one_request_finished_line(settings, logged):
    # /static is filled by collectstatic in the image; here, from the packages.
    settings.WHITENOISE_USE_FINDERS = True
    client = APIClient()

    response = client.get(SWAGGER_FILE)

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/javascript")
    assert response["X-Request-ID"]
    assert "Access-Control-Allow-Origin" not in response
    finished = [r for r in logged() if r["message"] == "request finished"]
    assert len(finished) == 1
    assert finished[0]["path"] == SWAGGER_FILE
    assert finished[0]["status"] == 200


def test_a_docs_request_logs_one_request_finished_line(anon, logged):
    anon.get("/schema")

    finished = [r for r in logged() if r["message"] == "request finished"]
    assert [(r["path"], r["status"]) for r in finished] == [("/schema", 200)]


def test_the_pages_were_checked_in_a_browser_with_these_versions():
    """core/docs.py allows ReDoc's two inline styles by their hash, and Swagger UI
    starts from Pulse's own script (core/templates/core/swagger_ui.js). Either may
    break with a new version, and only a browser shows it."""
    assert version("drf-spectacular-sidecar") == "2026.10.1", (
        "Open /redoc in a browser; take the hashes of any blocked inline style from "
        "the console into core/docs.py REDOC_STYLE_HASHES, then update this version"
    )
    assert version("drf-spectacular") == "0.30.0", (
        "Compare drf-spectacular's swagger_ui.js with core/templates/core/"
        "swagger_ui.js, try Authorize on /docs, then update this version"
    )
