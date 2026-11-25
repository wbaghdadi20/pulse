"""Every monitor answer says how long an outage takes to open an incident, and a
recovery to resolve it: the thresholds times interval_s."""

from typing import Any

import pytest

from tests.conftest import MONITOR_PAYLOAD, create_monitor

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def thresholds(settings):
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2


def times(body: dict[str, Any]) -> tuple[int, int]:
    return body["time_to_detect_s"], body["time_to_resolve_s"]


@pytest.mark.parametrize(
    "interval_s, detect, resolve", [(10, 30, 20), (86_400, 259_200, 172_800)]
)
def test_create_get_and_both_pages_answer_both_times(api, interval_s, detect, resolve):
    body = {**MONITOR_PAYLOAD, "interval_s": interval_s, "timeout_s": 5}

    created = api.post("/monitors/", body, format="json")
    one = api.get(f"/monitors/{created.json()['id']}/")
    listed = api.get("/monitors/")
    after = api.get("/monitors/?after=0")

    assert created.status_code == 201
    assert times(created.json()) == (detect, resolve)
    assert times(one.json()) == (detect, resolve)
    assert [times(row) for row in listed.json()["results"]] == [(detect, resolve)]
    assert [times(row) for row in after.json()["results"]] == [(detect, resolve)]


def test_a_patched_interval_changes_both_times_in_the_answer(api, monitor):
    response = api.patch(f"/monitors/{monitor.pk}/", {"interval_s": 600}, format="json")

    assert response.status_code == 200
    assert times(response.json()) == (1800, 1200)


def test_the_times_follow_the_thresholds_the_server_runs_with(api, settings):
    settings.PULSE_FAIL_THRESHOLD = 5
    settings.PULSE_OK_THRESHOLD = 1
    monitor = create_monitor(interval_s=60)

    assert times(api.get(f"/monitors/{monitor.pk}/").json()) == (300, 60)


def test_the_times_cannot_be_written(api, monitor):
    forged = {"time_to_detect_s": 1, "time_to_resolve_s": 1}

    created = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "name": "new", **forged}, format="json"
    )
    patched = api.patch(f"/monitors/{monitor.pk}/", forged, format="json")

    assert created.status_code == 201
    assert times(created.json()) == (90, 60)
    assert patched.status_code == 200
    assert times(patched.json()) == (90, 60)
