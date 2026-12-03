"""Every monitor in the API carries its latest check, without a query per monitor."""

from datetime import timedelta

import pytest
from django.utils import timezone

from monitors.models import Check, Monitor
from tests.conftest import MONITOR_PAYLOAD, create_monitor

pytestmark = pytest.mark.django_db


def add_check(monitor: Monitor, *, outcome: str = "up", minutes_ago: int = 0) -> Check:
    down = outcome == "down"
    return Check.objects.create(
        monitor=monitor,
        outcome=outcome,
        status_code=503 if down else 200,
        latency_ms=12,
        error_type="wrong_status" if down else None,
        checked_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


def make_monitors(count: int) -> list[Monitor]:
    monitors = [create_monitor(name=f"m{n}") for n in range(count)]
    for monitor in monitors:
        add_check(monitor, minutes_ago=5)
        add_check(monitor, outcome="down")
    return monitors


def test_the_list_shows_each_monitors_latest_check(api, monitor):
    add_check(monitor, minutes_ago=10)
    newest = add_check(monitor, outcome="down", minutes_ago=1)
    add_check(monitor, minutes_ago=5)  # inserted last, but older

    (row,) = api.get("/monitors/").json()["results"]

    assert row["latest_check"] == {
        "checked_at": newest.checked_at.isoformat().replace("+00:00", "Z"),
        "outcome": "down",
        "ok": False,
        "status_code": 503,
        "latency_ms": 12,
        "error_type": "wrong_status",
    }


@pytest.mark.parametrize(
    ("outcome", "ok"), [("up", True), ("degraded", True), ("down", False)]
)
def test_ok_says_whether_the_latest_check_passed(api, monitor, outcome, ok):
    add_check(monitor, outcome=outcome)

    latest = api.get(f"/monitors/{monitor.pk}/").json()["latest_check"]

    assert (latest["outcome"], latest["ok"]) == (outcome, ok)


def test_a_monitor_never_checked_has_no_latest_check(api, monitor):
    (row,) = api.get("/monitors/").json()["results"]

    assert row["latest_check"] is None


def test_latest_checks_are_not_mixed_up_between_monitors(api, monitor):
    other = create_monitor(name="other")
    add_check(monitor)
    add_check(other, outcome="down")

    rows = {row["name"]: row for row in api.get("/monitors/").json()["results"]}

    assert rows[monitor.name]["latest_check"]["ok"] is True
    assert rows["other"]["latest_check"]["ok"] is False


def test_one_monitor_shows_its_latest_check_too(api, monitor):
    add_check(monitor, outcome="down")

    assert api.get(f"/monitors/{monitor.pk}/").json()["latest_check"]["ok"] is False


def test_a_monitor_just_created_has_no_latest_check(api):
    response = api.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    assert response.json()["latest_check"] is None


def test_patch_answers_with_the_latest_check(api, monitor):
    add_check(monitor)

    body = api.patch(f"/monitors/{monitor.pk}/", {"timeout_s": 9}, format="json").json()

    assert body["latest_check"]["ok"] is True


def test_check_now_becomes_the_latest_check(api, monitor, fake_check):
    fake_check(ok=False, error_type="timeout")
    api.post(f"/monitors/{monitor.pk}/check/")

    latest = api.get(f"/monitors/{monitor.pk}/").json()["latest_check"]

    assert (latest["outcome"], latest["ok"], latest["error_type"]) == (
        "down",
        False,
        "timeout",
    )


@pytest.mark.parametrize("count", [1, 5])
def test_listing_monitors_takes_four_queries_however_many_there_are(
    api, db, django_assert_num_queries, count
):
    """No N+1: SET search_path into the organization, the token's user with their
    membership, COUNT, then one query for the page with every latest check in it."""
    make_monitors(count)

    with django_assert_num_queries(4):
        rows = api.get("/monitors/").json()["results"]

    assert [row["latest_check"]["ok"] for row in rows] == [False] * count
