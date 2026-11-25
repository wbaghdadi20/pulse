"""Every error answer of the API is JSON, those Django gives before or after DRF too:
an unknown slug, an unknown path, an unhandled error, a refused host or CSRF token."""

import pytest
from django.conf import settings
from django.test import Client
from rest_framework.test import APIClient

from accounts import tokens
from core import views
from monitors.views import MonitorListView

pytestmark = pytest.mark.django_db

NOT_FOUND = {"detail": "Not found."}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def test_the_tests_run_with_debug_off():
    """With DEBUG on, Django answers some of these with its HTML debug pages
    instead of the JSON ones tested here (README, API; docs/adr/0002)."""
    assert settings.DEBUG is False


def test_an_unknown_slug_is_json_with_debug_on_too(settings):
    settings.DEBUG = True

    response = APIClient().get("/t/nosuch/monitors/")

    assert response.status_code == 404
    assert response.headers["Content-Type"] == "application/json"
    assert response.json() == NOT_FOUND


@pytest.mark.parametrize(
    "path",
    ["/t/nosuch/monitors/", "/no-such-page", "/t/acme/no-such-page"],
    ids=["unknown slug", "unknown public path", "unknown path in acme"],
)
def test_a_404_outside_drf_is_json_with_the_id_and_the_security_headers(
    user, logged, path
):
    response = APIClient().get(
        path,
        HTTP_AUTHORIZATION=f"Bearer {tokens.issue(user.pk)}",
        HTTP_X_REQUEST_ID="abc-123",
    )

    assert response.status_code == 404
    assert response.headers["Content-Type"] == "application/json"
    assert response.json() == NOT_FOUND
    assert response.headers["X-Request-ID"] == "abc-123"
    assert SECURITY_HEADERS.items() <= dict(response.headers).items()
    (line,) = [line for line in logged() if line["message"] == "request finished"]
    assert (line["path"], line["status"], line["request_id"]) == (path, 404, "abc-123")


def test_a_404_is_json_even_when_a_browser_asks_for_html(user):
    token = f"Bearer {tokens.issue(user.pk)}"
    for path in ("/t/nosuch/monitors/", "/t/acme/monitors/999999/", "/no-such-page"):
        response = APIClient().get(
            path, HTTP_AUTHORIZATION=token, HTTP_ACCEPT="text/html"
        )

        assert response.headers["Content-Type"] == "application/json", path
        assert response.status_code == 404, path


def test_a_401_is_json_when_a_browser_asks_for_html(anon):
    response = anon.get("/monitors/", HTTP_ACCEPT="text/html")

    assert response.status_code == 401
    assert response.headers["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    ("view", "path"),
    [(views.HealthView, "/health"), (MonitorListView, "/t/acme/monitors/")],
    ids=["public", "in acme"],
)
def test_an_unhandled_error_is_a_json_500_and_its_traceback_is_logged(
    user, monkeypatch, logged, view, path
):
    def get(self, request):
        raise RuntimeError("the view broke")

    monkeypatch.setattr(view, "get", get)
    response = APIClient(raise_request_exception=False).get(
        path,
        HTTP_AUTHORIZATION=f"Bearer {tokens.issue(user.pk)}",
        HTTP_X_REQUEST_ID="abc-123",
    )

    assert response.status_code == 500
    assert response.headers["Content-Type"] == "application/json"
    assert response.json() == {"detail": "Server error."}
    assert "broke" not in response.content.decode()
    assert response.headers["X-Request-ID"] == "abc-123"
    lines = logged()
    (error,) = [line for line in lines if line["level"] == "ERROR"]
    assert "RuntimeError: the view broke" in error["exc_info"]
    assert error["request_id"] == "abc-123"
    (finished,) = [line for line in lines if line["message"] == "request finished"]
    assert (finished["status"], finished["request_id"]) == (500, "abc-123")


def test_a_host_not_allowed_is_a_json_400():
    response = Client().get("/health", HTTP_HOST="evil.example")

    assert response.status_code == 400
    assert response.headers["Content-Type"] == "application/json"
    assert response.json() == {"detail": "Bad request."}


def test_a_refused_csrf_token_is_a_json_403(acme):
    """Only views outside DRF check it, such as the live status page."""
    response = Client(enforce_csrf_checks=True).post("/t/acme/status/live")

    assert response.status_code == 403
    assert response.headers["Content-Type"] == "application/json"
    assert response.json() == {"detail": "CSRF verification failed."}
