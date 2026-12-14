"""A check is dated when its probe starts, so a result that finishes late never
overrides a newer one, and nothing resolves while a monitor is not checked."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from monitors import services, status_page, tasks
from monitors.models import Check, Incident, Monitor
from monitors.state import State
from monitors.verdict import Observation
from tests.conftest import create_monitor

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
PASSED = Observation(status_code=200, latency_ms=12, transport_error=None)
FAILED = Observation(status_code=None, latency_ms=30_000, transport_error="timeout")


class Clock:
    """Stands in for the database clock (and the process's, which the base code read
    after the probe). A probe moves it forward by how long it took."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(services, "database_clock", clock)
    monkeypatch.setattr(timezone, "now", clock)
    return clock


@pytest.fixture
def no_alerts(monkeypatch) -> None:
    monkeypatch.setattr(tasks.send_alert, "apply_async", lambda **kwargs: None)


def taking(
    clock: Clock, seconds: int, observation: Observation
) -> Callable[..., Observation]:
    def probe(monitor: Monitor, client: object = None) -> Observation:
        clock.now += timedelta(seconds=seconds)
        return observation

    return probe


def check(monkeypatch, clock: Clock, monitor: Monitor, start: datetime, probe) -> None:
    clock.now = start
    monkeypatch.setattr(services, "probe", probe)
    services.check_monitor(monitor)


def newest(monitor: Monitor) -> Check:
    return Check.objects.filter(monitor=monitor).order_by("-checked_at", "-id")[0]


def test_a_check_is_dated_when_its_probe_starts(monkeypatch, clock, monitor):
    check(monkeypatch, clock, monitor, T0, taking(clock, 30, PASSED))

    assert newest(monitor).checked_at == T0
    monitor.refresh_from_db()
    assert monitor.last_checked_at == T0


def a_late_failure_after_a_newer_success(monkeypatch, clock, monitor) -> None:
    """The scheduled check starts at t0 and times out at t0 + 30 s; meanwhile a check
    now starts at t0 + 5 s, passes, and is saved first."""
    check(
        monkeypatch, clock, monitor, T0 + timedelta(seconds=5), taking(clock, 1, PASSED)
    )
    check(monkeypatch, clock, monitor, T0, taking(clock, 30, FAILED))


def test_a_late_failure_does_not_override_a_newer_success(
    monkeypatch, clock, monitor, no_alerts
):
    a_late_failure_after_a_newer_success(monkeypatch, clock, monitor)

    assert newest(monitor).outcome == "up"
    monitor.refresh_from_db()
    assert monitor.last_checked_at == T0 + timedelta(seconds=5)
    assert not Incident.objects.filter(monitor=monitor).exists()


def test_saved_in_start_order_the_newer_success_is_still_the_newest(
    monkeypatch, clock, monitor, no_alerts
):
    """The late failure is saved first this time, then the check now."""
    check(monkeypatch, clock, monitor, T0, taking(clock, 30, FAILED))
    check(
        monkeypatch, clock, monitor, T0 + timedelta(seconds=5), taking(clock, 1, PASSED)
    )

    assert newest(monitor).outcome == "up"
    monitor.refresh_from_db()
    assert monitor.last_checked_at == T0 + timedelta(seconds=5)


def test_the_latest_check_shown_is_the_newer_success(
    api, monkeypatch, clock, monitor, no_alerts
):
    """`api` before `clock`: its token is made and checked on the real clock."""
    a_late_failure_after_a_newer_success(monkeypatch, clock, monitor)
    monkeypatch.undo()

    latest = api.get(f"/monitors/{monitor.pk}/").json()["latest_check"]

    assert (latest["outcome"], latest["checked_at"]) == ("up", "2026-12-14T02:00:05Z")


def test_a_late_failure_opens_no_incident_when_one_failure_would(
    monkeypatch, clock, monitor, no_alerts, settings
):
    settings.PULSE_FAIL_THRESHOLD = 1

    a_late_failure_after_a_newer_success(monkeypatch, clock, monitor)

    assert not Incident.objects.filter(monitor=monitor).exists()


def test_an_older_result_does_not_move_the_last_check_back(monkeypatch, clock, monitor):
    Monitor.objects.filter(pk=monitor.pk).update(
        last_checked_at=T0 + timedelta(minutes=1)
    )

    check(monkeypatch, clock, monitor, T0, taking(clock, 1, PASSED))

    monitor.refresh_from_db()
    assert monitor.last_checked_at == T0 + timedelta(minutes=1)


def test_a_first_check_sets_the_last_check(monkeypatch, clock, monitor):
    assert monitor.last_checked_at is None

    check(monkeypatch, clock, monitor, T0, taking(clock, 1, PASSED))

    monitor.refresh_from_db()
    assert monitor.last_checked_at == T0


def test_an_incident_left_unchecked_stays_open_and_stale(api, published):
    """The worker is gone: the tick still queues checks, nobody runs them."""
    now = timezone.now()
    shop = create_monitor(
        name="shop", is_public=True, last_checked_at=now - timedelta(minutes=10)
    )
    Monitor.objects.filter(pk=shop.pk).update(next_check_at=now - timedelta(minutes=1))
    incident = Incident.objects.create(monitor=shop, opened_at=now - timedelta(hours=1))

    tasks._enqueue_due_checks()
    page = status_page.build_status_page(now)
    shown = api.get(f"/monitors/{shop.pk}/").json()

    assert [message.args for message in published] == [(shop.pk,)]
    incident.refresh_from_db()
    assert incident.resolved_at is None
    (entry,) = page["monitors"]
    assert (entry["state"], entry["stale"]) == (State.DOWN, True)
    assert (shown["state"], shown["stale"]) == ("down", True)
