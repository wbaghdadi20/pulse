"""A "check now" is a diagnostic: it probes, judges and answers, and everything Pulse
says of the monitor stays as the scheduled checks left it (docs/adr/0002, 0008)."""

import logging
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone

from accounts.models import User
from core import pipeline
from monitors import daily, reliability, retention, services, status_page
from monitors.models import Alert, Check, CheckDay, CheckHour, Incident, Monitor
from orgs.models import Membership
from tests.conftest import FakeCheck, client_for, create_monitor, membership_of
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db

CLICKS = 10
SCHEDULED_CHECKS = 10


def click(api, monitor: Monitor, times: int = 1) -> dict[str, Any]:
    for _ in range(times):
        response = api.post(f"/monitors/{monitor.pk}/check/")
        assert response.status_code == 200
    answer: dict[str, Any] = response.json()
    return answer


def scheduled(monitor: Monitor, at: datetime, outcome: str = "up") -> None:
    down = outcome == "down"
    Check.objects.create(
        monitor=monitor,
        checked_at=at,
        outcome=outcome,
        status_code=503 if down else 200,
        latency_ms=100,
        error_type="wrong_status" if down else None,
    )
    Monitor.objects.filter(pk=monitor.pk).update(last_checked_at=at)


@pytest.fixture
def checked(fake_check: FakeCheck) -> Monitor:
    """An hourly public monitor with a target, checked on schedule until 8 hours ago:
    one check of ten failed. What a click sees next is a timeout after 9 s."""
    now = timezone.now()
    monitor = create_monitor(
        name="shop", is_public=True, interval_s=3600, availability_target="95.000"
    )
    alive_from(monitor, now - timedelta(days=2))
    Monitor.objects.filter(pk=monitor.pk).update(
        next_check_at=now + timedelta(minutes=30)
    )
    for hours in range(7 + SCHEDULED_CHECKS, 7, -1):
        scheduled(
            monitor, now - timedelta(hours=hours), "down" if hours == 12 else "up"
        )
    fake_check(status_code=200, latency_ms=9000)
    monitor.refresh_from_db()
    return monitor


@pytest.fixture
def soon() -> datetime:
    """One clock for before and after, later than every click: a recorded click would
    be inside the windows read."""
    return timezone.now() + timedelta(minutes=1)


# --- one test for each thing a manual check used to change --------------------------


def test_failing_and_passing_clicks_open_and_close_no_incident_and_send_no_alert(
    api, monitor, fake_check
):
    fake_check(ok=False)
    click(api, monitor, 3)
    assert not Incident.objects.exists()

    incident = Incident.objects.create(
        monitor=monitor, cause="3 failed checks in a row"
    )
    fake_check(ok=True)
    click(api, monitor, 2)

    incident.refresh_from_db()
    assert incident.resolved_at is None
    assert not Alert.objects.exists()


def test_slow_clicks_open_no_latency_incident(api, fake_check):
    monitor = create_monitor(degraded_latency_ms=1000)
    fake_check(status_code=200, latency_ms=5000)

    assert click(api, monitor, 3)["outcome"] == "degraded"

    assert not Incident.objects.exists()


def test_a_passing_click_between_failures_hides_no_outage(api, monitor, fake_check):
    fake_check(ok=False)
    services.check_monitor(monitor)
    services.check_monitor(monitor)
    fake_check(ok=True)
    click(api, monitor)
    fake_check(ok=False)
    services.check_monitor(monitor)

    assert Incident.objects.filter(monitor=monitor, resolved_at=None).count() == 1


def test_clicks_leave_the_last_check_time_and_the_state(api, checked):
    before = api.get(f"/monitors/{checked.pk}/").json()
    assert before["state"] == "unknown"

    click(api, checked, CLICKS)

    after = api.get(f"/monitors/{checked.pk}/").json()
    assert after["last_checked_at"] == before["last_checked_at"]
    assert (after["state"], after["stale"]) == ("unknown", before["stale"])


def test_a_click_is_not_the_latest_check(api, checked):
    before = api.get(f"/monitors/{checked.pk}/").json()["latest_check"]

    click(api, checked, CLICKS)

    assert api.get(f"/monitors/{checked.pk}/").json()["latest_check"] == before


@pytest.mark.parametrize(
    ("field", "value"),
    [("uptime_percent", 90.0), ("checks", SCHEDULED_CHECKS), ("p95_latency_ms", 100)],
)
def test_clicks_are_not_in_uptime_or_latency(api, checked, soon, field, value):
    click(api, checked, CLICKS)

    assert services.get_uptime(checked, 7, soon)[field] == value


def test_clicks_cover_no_hour(api, checked, soon):
    before = services.get_uptime(checked, 7, soon)["coverage_percent"]

    click(api, checked, CLICKS)

    assert services.get_uptime(checked, 7, soon)["coverage_percent"] == before


def test_clicks_are_not_in_the_breakdown(api, checked, soon):
    before = services.get_breakdown(checked, 7, per_day=True, now=soon)
    assert before["outcomes"]["down"] == 1

    click(api, checked, CLICKS)

    assert services.get_breakdown(checked, 7, per_day=True, now=soon) == before


def test_clicks_are_not_in_the_hourly_and_daily_sums(api, checked):
    click(api, checked, CLICKS)

    now = timezone.now()
    retention.roll_up(now + timedelta(hours=2))
    daily.roll_up_days(now + timedelta(days=2))

    for summed in (CheckHour, CheckDay):
        counts = summed.objects.filter(monitor_id=checked.pk).values_list(
            "checks", flat=True
        )
        assert sum(counts) == SCHEDULED_CHECKS, summed


def test_clicks_are_not_on_the_public_status_page(api, checked, soon):
    before = status_page.build_status_page(soon)
    assert [shown["name"] for shown in before["monitors"]] == ["shop"]

    click(api, checked, CLICKS)

    assert status_page.build_status_page(soon) == before


def test_clicks_are_not_in_the_reliability_report_or_its_target(api, checked, soon):
    period = reliability.period(7, None, soon)
    before = reliability.report(period, None, soon)
    (shown,) = before["monitors"]
    assert shown["checks"] == SCHEDULED_CHECKS

    click(api, checked, CLICKS)

    assert reliability.report(period, None, soon) == before


def test_a_click_does_not_hide_a_monitor_nobody_checks(api, checked, soon):
    assert pipeline._counted_and_stale_here(soon) == (1, 1)

    click(api, checked, CLICKS)

    assert pipeline._counted_and_stale_here(soon) == (1, 1)


def test_a_click_writes_nothing(api, checked):
    """The monitor's row whole, `next_check_at` included, and no check."""
    before = Monitor.objects.filter(pk=checked.pk).values().get()

    click(api, checked, CLICKS)

    assert Monitor.objects.filter(pk=checked.pk).values().get() == before
    assert Check.objects.count() == SCHEDULED_CHECKS


# --- the answer ---------------------------------------------------------------------


def test_the_answer_gives_the_result_apart_from_the_monitors_state(api, checked):
    """Failing now, but the last scheduled result is too old to say so."""
    assert click(api, checked) == {
        "outcome": "down",
        "ok": False,
        "status_code": 200,
        "latency_ms": 9000,
        "error_type": "timeout",
        "recorded": False,
        "state": "unknown",
        "open_incidents": [],
        "next_check_at": api.get(f"/monitors/{checked.pk}/").json()["next_check_at"],
    }


def test_a_passing_click_during_an_outage_names_the_incident_still_open(
    api, monitor, fake_check
):
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    fake_check(ok=True)

    answer = click(api, monitor)

    incident = Incident.objects.get()
    assert (answer["outcome"], answer["recorded"], answer["state"]) == (
        "up",
        False,
        "down",
    )
    (shown,) = answer["open_incidents"]
    assert datetime.fromisoformat(shown.pop("opened_at")) == incident.opened_at
    assert shown == {
        "id": incident.pk,
        "kind": "availability",
        "cause": "3 failed checks in a row",
    }


def test_the_answer_names_the_open_incidents_of_both_kinds_and_no_ended_one(
    api, monitor, fake_check
):
    now = timezone.now()
    Incident.objects.create(
        monitor=monitor, opened_at=now - timedelta(days=1), resolved_at=now
    )
    for hours, kind in ((2, "latency"), (1, "availability")):
        Incident.objects.create(
            monitor=monitor, kind=kind, opened_at=now - timedelta(hours=hours)
        )

    answer = click(api, monitor)

    assert [shown["kind"] for shown in answer["open_incidents"]] == [
        "latency",
        "availability",
    ]
    assert answer["state"] == "down"


def test_the_answer_is_the_monitor_as_the_probe_left_it(api, monitor, monkeypatch):
    """A probe can take `timeout_s`: an incident opened meanwhile is in the answer."""

    def opened_meanwhile(monitor: Monitor) -> Any:
        Incident.objects.create(monitor=monitor)
        return FakeCheck().observation

    monkeypatch.setattr(services, "probe", opened_meanwhile)

    answer = click(api, monitor)

    assert (answer["state"], len(answer["open_incidents"])) == ("down", 1)


def test_a_monitor_deleted_while_it_is_probed_is_a_404(api, monitor, monkeypatch):
    def deleted_meanwhile(monitor: Monitor) -> Any:
        Monitor.objects.filter(pk=monitor.pk).update(
            deleted_at=timezone.now(), purge_after=timezone.now()
        )
        return FakeCheck().observation

    monkeypatch.setattr(services, "probe", deleted_meanwhile)

    assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 404


# --- what stays -----------------------------------------------------------------------


def test_a_role_that_may_not_check_sends_no_request(monitor, fake_check):
    reader = User.objects.create_user("reader@example.com")
    membership_of(reader, role=Membership.Role.MEMBER)

    assert client_for(reader).post(f"/monitors/{monitor.pk}/check/").status_code == 403
    assert fake_check.calls == []


def test_a_blocked_address_is_not_called(api, monitor, dns):
    dns["target"] = ["10.0.0.1"]

    answer = click(api, monitor)

    assert (answer["outcome"], answer["error_type"]) == ("down", "blocked")


def test_clicks_are_rate_limited(api, monitor, fake_check, settings, one_clock_minute):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 2
    click(api, monitor, 2)

    assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 429
    assert len(fake_check.calls) == 2


def test_a_click_leaves_one_log_line(api, monitor, fake_check, caplog):
    fake_check(ok=False)

    with caplog.at_level(logging.INFO, logger="monitors.services"):
        click(api, monitor)

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "monitors.services"
    ] == [f"check_now: monitor {monitor.pk} outcome=down error=timeout, not recorded"]
