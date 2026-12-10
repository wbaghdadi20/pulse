"""A threshold counts raw checks, and the hourly prune decides how many a daily
monitor still has. Why a threshold above PULSE_RAW_CHECK_DAYS is refused at
startup (pulse.E014): docs/adr/0004, amended 2026-11-25."""

from datetime import UTC, datetime, timedelta

import pytest

from monitors import incident_rules, retention
from monitors.incidents import Action
from monitors.models import Check, Incident, Monitor
from tests.conftest import create_monitor


def availability(monitor: Monitor) -> Action:
    return incident_rules.evaluate_incidents(monitor)[Incident.Kind.AVAILABILITY]


pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
# Tuesday 1 December 2026, 09:30 UTC: the first of a daily monitor's checks.
FIRST = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def week_kept(settings):
    settings.PULSE_RAW_CHECK_DAYS = 7
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2


@pytest.fixture
def daily() -> Monitor:
    return create_monitor(name="daily", interval_s=86_400, timeout_s=5)


def checks(monitor: Monitor, count: int, *, outcome: str, newest_late=timedelta()):
    """`count` daily checks from FIRST on, the newest `newest_late` after its slot.
    Returns when the newest was saved."""
    for day in range(count):
        at = FIRST + day * DAY + (newest_late if day == count - 1 else timedelta())
        Check.objects.create(
            monitor=monitor,
            checked_at=at,
            outcome=outcome,
            status_code=503 if outcome == "down" else 200,
            latency_ms=12,
            error_type="wrong_status" if outcome == "down" else None,
        )
    return at


def hourly_job(at: datetime) -> None:
    """What beat runs at ten past every hour, as of `at`."""
    retention.roll_up(at)
    retention.prune(at)


def last_run_before(moment: datetime) -> datetime:
    """The last ten-past-the-hour at or before `moment`."""
    run = moment.replace(minute=10, second=0, microsecond=0)
    return run if run <= moment else run - timedelta(hours=1)


def test_a_threshold_equal_to_the_days_kept_opens_even_with_a_late_check(
    settings, daily
):
    """Seven checks span six days: a day of slack for late checks."""
    settings.PULSE_FAIL_THRESHOLD = 7
    newest = checks(daily, 7, outcome="down", newest_late=timedelta(hours=23))
    hourly_job(last_run_before(newest))

    assert Check.objects.filter(monitor=daily).count() == 7
    assert availability(daily) is Action.OPEN


def test_one_more_than_the_days_kept_opens_only_when_the_newest_check_is_on_time(
    settings, daily
):
    """Eight checks span exactly seven days: the oldest survives only if no
    ten-past-the-hour run fell after the hour it was in, a week later."""
    settings.PULSE_FAIL_THRESHOLD = 8
    on_time = checks(daily, 8, outcome="down")
    hourly_job(last_run_before(on_time))  # 09:10: keeps everything from 09:00

    assert availability(daily) is Action.OPEN


def test_one_more_than_the_days_kept_misses_when_the_newest_check_is_late(
    settings, daily
):
    settings.PULSE_FAIL_THRESHOLD = 8
    late = checks(daily, 8, outcome="down", newest_late=timedelta(minutes=45))
    hourly_job(last_run_before(late))  # 10:10: the first check, at 09:30, goes

    assert Check.objects.filter(monitor=daily).count() == 7
    assert availability(daily) is Action.NOTHING
    assert not Incident.objects.exists()


def test_an_ok_threshold_above_the_days_kept_can_leave_the_incident_open(
    settings, daily
):
    settings.PULSE_OK_THRESHOLD = 8
    incident_rules.open_incident_for(daily, cause="by hand")
    late = checks(daily, 8, outcome="up", newest_late=timedelta(minutes=45))
    hourly_job(last_run_before(late))

    assert availability(daily) is Action.NOTHING
    assert Incident.objects.get().resolved_at is None


def test_an_ok_threshold_equal_to_the_days_kept_resolves_it(settings, daily):
    settings.PULSE_OK_THRESHOLD = 7
    incident_rules.open_incident_for(daily, cause="by hand")
    late = checks(daily, 7, outcome="up", newest_late=timedelta(hours=23))
    hourly_job(last_run_before(late))

    assert availability(daily) is Action.RESOLVE
