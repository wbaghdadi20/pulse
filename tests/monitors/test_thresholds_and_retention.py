"""A threshold counts raw checks, and the hourly prune decides how many a daily
monitor still has. Why a threshold above PULSE_RAW_CHECK_DAYS is refused at
startup (pulse.E014): docs/adr/0004, amended 2026-11-25. When the prune runs never
changes what opens or ends (amended 2026-12-25)."""

import random
from datetime import UTC, datetime, timedelta

import pytest

from monitors import incident_rules, retention
from monitors.incidents import Action
from monitors.models import Check, Incident, Monitor
from tests.conftest import create_monitor
from tests.monitors.simulation import SLOW_MS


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


def test_an_open_incident_ends_though_its_passes_take_longer_than_the_days_kept(
    settings, daily
):
    """The prune leaves the eight checks it needs, the oldest over a week old."""
    settings.PULSE_OK_THRESHOLD = 8
    incident_rules.open_incident_for(daily, cause="by hand", opened_at=FIRST - DAY)
    late = checks(daily, 8, outcome="up", newest_late=timedelta(minutes=45))
    hourly_job(last_run_before(late))

    assert availability(daily) is Action.RESOLVE


def test_an_ok_threshold_equal_to_the_days_kept_resolves_it(settings, daily):
    settings.PULSE_OK_THRESHOLD = 7
    incident_rules.open_incident_for(daily, cause="by hand")
    late = checks(daily, 7, outcome="up", newest_late=timedelta(hours=23))
    hourly_job(last_run_before(late))

    assert availability(daily) is Action.RESOLVE


@pytest.mark.parametrize("hourly_job", [True, False])
def test_a_fast_answer_from_before_a_long_outage_still_counts(simulate, hourly_job):
    """Eight days old, before two failed checks that say nothing about speed: the
    prune leaves it, as one of the newest two answers."""
    monitor = create_monitor(
        interval_s=86_400, timeout_s=5, degraded_latency_ms=SLOW_MS - 100
    )
    simulation = simulate(monitor, hourly_job=hourly_job).checks("SSSP" + "F.....F")
    assert simulation.is_open(Incident.Kind.LATENCY)

    simulation.checks("P")
    assert not simulation.is_open(Incident.Kind.LATENCY)


@pytest.mark.parametrize("raw_days", [3, 7, 10])
@pytest.mark.parametrize("seed", range(6))
def test_the_prune_never_changes_when_an_incident_opens_or_ends(
    simulate, settings, seed, raw_days
):
    """Both kinds, over random answers and lost checks, on monitors slow enough for
    the prune to delete checks their windows would reach. Halfway, the interval
    grows: an open incident keeps passes that take longer than the days kept."""
    choice = random.Random(seed)
    slots = "".join(choice.choice("PPPSSFFF..") for _ in range(160))

    def incidents_with(hourly_job: bool) -> list[tuple[object, ...]]:
        monitor = create_monitor(
            name=f"pruned {hourly_job}",
            interval_s=6 * 3600,
            timeout_s=5,
            degraded_latency_ms=SLOW_MS - 100,
        )
        simulation = simulate(monitor, hourly_job=hourly_job)
        settings.PULSE_RAW_CHECK_DAYS = raw_days
        simulation.checks(slots[:80]).change(interval_s=86_400).checks(slots[80:])
        return [
            (i.kind, i.opened_at, i.resolved_at, i.pattern, i.recovery_passes, i.cause)
            for kind in Incident.Kind
            for i in simulation.incidents(kind)
        ]

    pruned = incidents_with(hourly_job=True)

    assert pruned == incidents_with(hourly_job=False)
    assert {kind for kind, *_ in pruned} == set(Incident.Kind)


def test_a_latency_incident_ends_though_a_check_a_week_fails(simulate):
    """Ten daily answers hold a failed check or two, and are older than what is kept."""
    monitor = create_monitor(
        interval_s=60, timeout_s=5, degraded_latency_ms=SLOW_MS - 100
    )
    simulation = simulate(monitor, hourly_job=True).checks("SP" * 8 + "S")
    simulation.change(interval_s=86_400)

    simulation.checks("PPPPPFPPPP")
    assert simulation.is_open(Incident.Kind.LATENCY), "nine fast answers"
    simulation.checks("P")
    assert not simulation.is_open(Incident.Kind.LATENCY)


@pytest.mark.parametrize("hourly_job", [True, False])
def test_an_answer_the_prune_may_delete_never_ends_one_opened_by_hand(
    simulate, hourly_job
):
    """The fast answer is from before it opened, and over a week old: it is there or
    not depending on when the prune ran."""
    monitor = create_monitor(
        interval_s=86_400, timeout_s=5, degraded_latency_ms=SLOW_MS - 100
    )
    simulation = simulate(monitor, hourly_job=hourly_job).checks("PF.......F")
    incident_rules.open_incident_for(simulation.monitor, kind=Incident.Kind.LATENCY)

    simulation.checks("P")
    assert simulation.is_open(Incident.Kind.LATENCY)
    simulation.checks("P")
    assert not simulation.is_open(Incident.Kind.LATENCY)
