"""A monitor's day, summed up by one statement (monitors/daily.py): its counts, the
time its checks stand for (test_time_read.py checks the time against random
histories), and the team it was in for each hour. The same whether its checks are raw or rolled into hours."""

import importlib
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import connection

from monitors import daily, retention
from monitors.models import (
    HOUR_MS,
    Check,
    CheckHour,
    Monitor,
    MonitorIntervalPeriod,
    MonitorTeamPeriod,
)
from tests.conftest import create_monitor, create_team

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 3)
MIDNIGHT = datetime(2026, 11, 3, tzinfo=UTC)
NOW = datetime(2026, 11, 10, 12, 30, tzinfo=UTC)
# The bucket of 100 ms (monitors/latency.py), as stored.
B100 = "48"
MINUTE_MS = 60_000


def at(hour: int, minute: int = 0, day: int = 0) -> datetime:
    return MIDNIGHT + timedelta(days=day, hours=hour, minutes=minute)


COUNTS_FROM = importlib.import_module(
    "monitors.migrations.0043_folded_hours"
).COUNTS_FROM


def counted_again() -> None:
    """The periods a test dated by hand count from what their dates say, as the
    migration reads them."""
    with connection.cursor() as cursor:
        cursor.execute(COUNTS_FROM)


def alive_from(monitor: Monitor, moment: datetime) -> Monitor:
    """Created at `moment`, its first team and interval periods starting then."""
    Monitor.all_objects.filter(pk=monitor.pk).update(created_at=moment)
    MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).update(since=moment)
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(since=moment)
    counted_again()
    return Monitor.all_objects.get(pk=monitor.pk)


def deleted_at(monitor: Monitor, moment: datetime) -> None:
    Monitor.all_objects.filter(pk=monitor.pk).update(
        deleted_at=moment, purge_after=moment + timedelta(days=7)
    )
    counted_again()


def moved(monitor: Monitor, team_id: int | None, moment: datetime) -> None:
    """Moved at `moment`: the trigger writes the periods, dated here."""
    Monitor.all_objects.filter(pk=monitor.pk).update(team_id=team_id)
    closed, opened = MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).order_by(
        "-since", "-pk"
    )[:2][::-1]
    MonitorTeamPeriod.objects.filter(pk=closed.pk).update(until=moment)
    MonitorTeamPeriod.objects.filter(pk=opened.pk).update(since=moment)


def restored_at(monitor: Monitor, moment: datetime) -> None:
    """The trigger opens the period on the real clock, dated here."""
    Monitor.all_objects.filter(pk=monitor.pk).update(deleted_at=None, purge_after=None)
    MonitorIntervalPeriod.objects.filter(
        monitor_id=monitor.pk, until__isnull=True
    ).update(since=moment)
    counted_again()


def interval_changed_at(monitor: Monitor, seconds: int, moment: datetime) -> None:
    """Changed at `moment`: the trigger writes the periods, dated here."""
    Monitor.all_objects.filter(pk=monitor.pk).update(interval_s=seconds)
    closed, opened = MonitorIntervalPeriod.objects.filter(
        monitor_id=monitor.pk
    ).order_by("-since", "-pk")[:2][::-1]
    MonitorIntervalPeriod.objects.filter(pk=closed.pk).update(until=moment)
    MonitorIntervalPeriod.objects.filter(pk=opened.pk).update(since=moment)
    counted_again()


def checks_every_minute(
    monitor: Monitor,
    hours: range | list[int],
    *,
    day: int = 0,
    outcome: str = "up",
    during_maintenance: bool = False,
    minutes: range = range(60),
) -> None:
    down = outcome == "down"
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=at(hour, minute, day),
            outcome=outcome,
            status_code=500 if down else 200,
            latency_ms=100,
            error_type="wrong_status" if down else None,
            during_maintenance=during_maintenance,
        )
        for hour in hours
        for minute in minutes
    )


def set_outcome(monitor: Monitor, hour: int, minutes: range, **fields: Any) -> None:
    Check.objects.filter(
        monitor=monitor,
        checked_at__gte=at(hour, minutes.start),
        checked_at__lt=at(hour, minutes.stop),
    ).update(**fields)


def rows(first: date = DAY, last: date = DAY) -> list[dict[str, Any]]:
    return [
        asdict(figures)
        for figures in sorted(
            daily.figures(first, last, NOW),
            key=lambda f: (f.monitor_id, f.day, f.team_id or 0),
        )
    ]


def hours_of(day: dict[str, Any]) -> float:
    eligible_ms: int = day["eligible_ms"]
    return eligible_ms / HOUR_MS


def row(monitor: Monitor, **expected: Any) -> dict[str, Any]:
    """A day of no checks, with `expected` on top."""
    return {
        "monitor_id": monitor.pk,
        "day": DAY,
        "team_id": monitor.team_id,
        "checks": 0,
        "failures": 0,
        "degraded": 0,
        "maintenance_checks": 0,
        "maintenance_failures": 0,
        "maintenance_degraded": 0,
        "invalid_checks": 0,
        "eligible_ms": 24 * HOUR_MS,
        "maintenance_ms": 0,
        "judged_ms": 0,
        "degraded_ms": 0,
        "down_ms": 0,
        "checks_due": 1440,
        "time_estimated": False,
        "coverage_line": 90,
        "latency_buckets": {},
        "passing_latency_buckets": {},
        "status_counts": {},
        "error_counts": {},
        **expected,
    }


@pytest.fixture
def busy_day() -> Monitor:
    """A 60 s monitor's day: a check a minute except 06:00 to 11:59; ten down at
    02:00, five degraded at 03:00, the 20:00 hour in maintenance with three down."""
    monitor = alive_from(create_monitor(interval_s=60), at(0, day=-1))
    hours = [h for h in range(24) if not 6 <= h < 12]
    checks_every_minute(monitor, hours)
    set_outcome(
        monitor,
        2,
        range(10),
        outcome="down",
        status_code=500,
        error_type="wrong_status",
    )
    set_outcome(monitor, 3, range(5), outcome="degraded")
    set_outcome(monitor, 20, range(60), during_maintenance=True)
    set_outcome(
        monitor,
        20,
        range(3),
        outcome="down",
        status_code=500,
        error_type="wrong_status",
    )
    return monitor


BUSY_DAY = {
    "checks": 18 * 60,
    "failures": 13,
    "degraded": 5,
    "maintenance_checks": 60,
    "maintenance_failures": 3,
    "maintenance_degraded": 0,
    "eligible_ms": 23 * HOUR_MS,
    "maintenance_ms": HOUR_MS,
    # The last check before the six silent hours stands ten seconds longer.
    "judged_ms": 17 * HOUR_MS + 10_000,
    "degraded_ms": 5 * MINUTE_MS,
    "down_ms": 10 * MINUTE_MS,
    "latency_buckets": {B100: 18 * 60},
    "passing_latency_buckets": {B100: 18 * 60 - 13},
    "status_counts": {"200": 18 * 60 - 13, "500": 13},
    "error_counts": {"wrong_status": 13},
}


def test_a_day_of_raw_checks_adds_up_to_its_hand_counted_figures(busy_day):
    assert rows() == [row(busy_day, **BUSY_DAY)]


def test_the_same_day_read_from_its_hours_gives_the_same_figures(busy_day):
    before = rows()

    retention.roll_up(NOW)
    Check.objects.all().delete()

    assert CheckHour.objects.filter(monitor=busy_day, checks__gt=0).count() == 18
    assert rows() == before


@pytest.mark.parametrize("rolled", [False, True], ids=["raw", "rolled"])
def test_invalid_checks_lower_coverage_only_never_availability(busy_day, rolled):
    """An hour of invalid checks only (docs/adr/0057): no result, so unobserved; in no
    count but invalid_checks."""
    set_outcome(busy_day, 4, range(60), outcome="invalid", status_code=None)
    if rolled:
        retention.roll_up(NOW)
        Check.objects.all().delete()

    assert rows() == [
        row(
            busy_day,
            **{
                **BUSY_DAY,
                "checks": 17 * 60,
                "invalid_checks": 60,
                "judged_ms": 16 * HOUR_MS + 10_000,
                "latency_buckets": {B100: 17 * 60},
                "passing_latency_buckets": {B100: 17 * 60 - 13},
                "status_counts": {"200": 17 * 60 - 13, "500": 13},
            },
        )
    ]


def test_hours_summed_up_after_the_last_day_are_never_read(busy_day):
    """The statement reads the hours of its own days only: a later hour's counts,
    here one Postgres cannot read as a number, are never unpacked."""
    retention.roll_up(NOW)
    CheckHour.objects.create(
        monitor=busy_day,
        hour=at(12, day=3),
        checks=1,
        failures=0,
        degraded=0,
        maintenance_checks=0,
        maintenance_failures=0,
        maintenance_degraded=0,
        latency_buckets={B100: 1},
        status_counts={"200": "not a count"},
    )

    assert rows() == [row(busy_day, **BUSY_DAY)]


def test_hours_before_its_creation_are_not_counted():
    monitor = alive_from(create_monitor(interval_s=60), at(10, 30))
    checks_every_minute(monitor, range(11, 24))
    checks_every_minute(monitor, [10], minutes=range(30, 60))

    assert rows() == [
        row(
            monitor,
            checks=14 * 60 - 30,
            eligible_ms=13 * HOUR_MS + 30 * MINUTE_MS - 10_000,
            judged_ms=13 * HOUR_MS + 30 * MINUTE_MS - 10_000,
            checks_due=14 * 60 - 30,
            latency_buckets={B100: 14 * 60 - 30},
            passing_latency_buckets={B100: 14 * 60 - 30},
            status_counts={"200": 14 * 60 - 30},
        )
    ]


def test_hours_after_its_deletion_are_not_counted_and_later_days_have_no_row():
    monitor = alive_from(create_monitor(interval_s=60), at(0, day=-1))
    checks_every_minute(monitor, range(15))
    checks_every_minute(monitor, [15], minutes=range(20))
    deleted_at(monitor, at(15, 20))

    (figures,) = rows(DAY, DAY + timedelta(days=2))

    assert figures["day"] == DAY
    assert figures["eligible_ms"] == 15 * HOUR_MS + 20 * MINUTE_MS
    assert figures["judged_ms"] == figures["eligible_ms"]
    assert (figures["checks"], figures["checks_due"]) == (920, 920)


def test_a_move_splits_the_day_between_the_teams_by_the_hour():
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(create_monitor(interval_s=60, team=erp), at(0, day=-1))
    checks_every_minute(monitor, range(24))
    set_outcome(
        monitor, 1, range(2), outcome="down", status_code=500, error_type="timeout"
    )
    moved(monitor, web.pk, at(14, 0))

    found = {r["team_id"]: r for r in rows()}

    assert set(found) == {erp.pk, web.pk}
    assert (hours_of(found[erp.pk]), found[erp.pk]["checks"]) == (14, 14 * 60)
    assert found[erp.pk]["failures"] == 2
    assert found[erp.pk]["down_ms"] == 2 * MINUTE_MS
    assert (hours_of(found[web.pk]), found[web.pk]["checks"]) == (10, 10 * 60)
    assert found[web.pk]["failures"] == 0


def test_a_move_inside_an_hour_gives_that_hour_to_the_team_it_started_in():
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(create_monitor(interval_s=60, team=erp), at(0, day=-1))
    checks_every_minute(monitor, range(24))
    moved(monitor, web.pk, at(14, 30))

    found = {r["team_id"]: hours_of(r) for r in rows()}

    assert found == {erp.pk: 15, web.pk: 9}


def test_moving_back_and_forth_in_a_day_gives_one_row_per_team():
    erp = create_team("ERP")
    monitor = alive_from(create_monitor(interval_s=60, team=erp), at(0, day=-1))
    moved(monitor, None, at(8))
    moved(monitor, erp.pk, at(10))

    found = {r["team_id"]: hours_of(r) for r in rows()}

    assert found == {erp.pk: 22, None: 2}


def test_an_alive_monitor_with_no_check_that_day_gets_a_row_of_no_data():
    """Missing data is uncovered, never absent: a report never reads it as up."""
    monitor = alive_from(create_monitor(interval_s=60), at(0, day=-1))

    assert rows() == [row(monitor)]


def test_every_day_of_the_range_gets_its_row():
    monitor = alive_from(create_monitor(interval_s=60), at(0, day=-1))
    checks_every_minute(monitor, [5], day=1)

    found = rows(DAY, DAY + timedelta(days=2))

    assert [(r["day"], r["checks"]) for r in found] == [
        (DAY, 0),
        (DAY + timedelta(days=1), 60),
        (DAY + timedelta(days=2), 0),
    ]


def test_a_monitor_of_another_day_is_left_out():
    alive_from(create_monitor(name="later", interval_s=60), at(0, day=1))

    assert rows() == []


def test_today_counts_up_to_now():
    monitor = alive_from(create_monitor(interval_s=60), at(0, day=-1))

    (figures,) = daily.figures(DAY, DAY, at(9, 41))

    assert figures.monitor_id == monitor.pk
    assert (figures.eligible_ms, figures.checks_due) == (581 * MINUTE_MS, 581)


def test_a_check_from_the_day_before_counts_for_its_part_of_the_day():
    monitor = alive_from(create_monitor(interval_s=86_400, timeout_s=5), at(0, day=-1))
    Check.objects.create(
        monitor=monitor, checked_at=at(23, day=-1), outcome="up", latency_ms=100
    )

    (figures,) = daily.figures(DAY, DAY, NOW)

    assert figures.eligible_ms == 24 * HOUR_MS
    assert figures.judged_ms == 23 * HOUR_MS + 10_000


def test_the_queries_do_not_grow_with_monitors(django_assert_num_queries):
    for n in range(5):
        alive_from(create_monitor(name=f"m{n}", interval_s=60), at(0, day=-1))

    with django_assert_num_queries(2):
        daily.figures(DAY, DAY + timedelta(days=6), NOW)
