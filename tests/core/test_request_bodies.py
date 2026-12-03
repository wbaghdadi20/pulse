"""Request bodies are JSON only: a form or multipart body is a 415, malformed JSON a
400, and a request without a body is answered as before."""

from urllib.parse import urlencode

import pytest

from monitors.models import Monitor
from tests.conftest import MONITOR_PAYLOAD

pytestmark = pytest.mark.django_db

FORM = "application/x-www-form-urlencoded"
# A form has no null: an empty value is the nearest.
AS_A_FORM = {**MONITOR_PAYLOAD, "team_id": ""}


def test_a_json_body_is_read(api):
    response = api.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    assert response.json()["name"] == "backend"


def test_a_json_body_with_an_invalid_field_is_the_usual_400_on_that_field(api):
    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "interval_s": 86_401}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "interval_s": ["Ensure this value is less than or equal to 86400."]
    }


def test_malformed_json_is_a_400_with_a_detail(api):
    response = api.post("/monitors/", '{"name": ', content_type="application/json")

    assert response.status_code == 400
    assert response.json()["detail"].startswith("JSON parse error")
    assert not Monitor.objects.exists()


def test_a_form_body_is_a_415_and_creates_nothing(api):
    response = api.post("/monitors/", urlencode(AS_A_FORM), content_type=FORM)

    assert response.status_code == 415
    assert response.json() == {"detail": f'Unsupported media type "{FORM}" in request.'}
    assert not Monitor.objects.exists()


def test_a_multipart_body_is_a_415_and_creates_nothing(api):
    response = api.post("/monitors/", AS_A_FORM, format="multipart")

    assert response.status_code == 415
    assert response.json()["detail"].startswith(
        'Unsupported media type "multipart/form-data'
    )
    assert not Monitor.objects.exists()


def test_a_form_login_is_a_415(anon):
    """What `curl -d email=... -d password=...` sends."""
    body = urlencode({"email": "owner@example.com", "password": "x"})

    response = anon.post("/login", body, content_type=FORM)

    assert response.status_code == 415


def test_requests_without_a_body_are_answered_as_before(api, monitor, fake_check):
    assert api.get("/monitors/").status_code == 200
    assert api.get(f"/monitors/{monitor.pk}/").status_code == 200
    assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200
    assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204
