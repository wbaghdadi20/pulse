"""The status page's figures, from stored days where there are, against the same time
read day by day from hours and checks and added up here (docs/adr/0065, part 2, and
docs/adr/0072)."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from random import Random
from typing import Any

import pytest
from django.db import connection
from django.db.models import Q

from monitors import (
    daily,
    estimates,
    retention,
    status_figures,
    status_page,
    uptime,
)
from monitors.models import Check, CheckHour, Monitor
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import (
    alive_from,
    deleted_at,
    interval_changed_at,
    moved,
    restored_at,
)

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 10, 14, 25, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def public(name: str, since: datetime, interval_s: int = 900, **fields: Any) -> Monitor:
    monitor = create_monitor(name=name, interval_s=interval_s, is_public=True, **fields)
    return alive_from(monitor, since)


def checked(
    monitor: Monitor, start: datetime, end: datetime, outcome: str = "up", **fields: Any
) -> None:
    """A check at each of its intervals, three seconds after it is due."""
    step = timedelta(seconds=monitor.interval_s)
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=start + n * step + timedelta(seconds=3),
            outcome=outcome,
            latency_ms=100 + n % 7 * 40,
            **fields,
        )
        for n in range((end - start) // step)
    )


def an_organization_with_every_kind_of_time() -> None:
    """Downtime, slow and invalid checks, maintenance, hours without a check, a window
    that begins inside a day, a changed interval, moves, a deletion undone; and a
    private and a deleted monitor, never on the page."""
    erp, web = create_team("ERP"), create_team("Web")
    long_ago, start = NOW - 100 * DAY, NOW - 92 * DAY

    steady = public("steady", long_ago)
    checked(steady, start, NOW)

    troubled = public("troubled", long_ago)
    checked(troubled, start, NOW - 60 * DAY)
    checked(troubled, NOW - 60 * DAY, NOW - 58 * DAY, "down")
    checked(troubled, NOW - 58 * DAY, NOW - 50 * DAY, "degraded")
    checked(troubled, NOW - 50 * DAY, NOW - 49 * DAY, "invalid")
    checked(troubled, NOW - 49 * DAY, NOW - 48 * DAY, during_maintenance=True)
    checked(troubled, NOW - 48 * DAY, NOW - 47 * DAY, "down", during_maintenance=True)
    checked(troubled, NOW - 40 * DAY, NOW - 3 * HOUR)
    checked(troubled, NOW - 3 * HOUR, NOW, "down")

    moving = public("moving", long_ago, team=erp)
    checked(moving, NOW - 30 * DAY, NOW - 10 * DAY)
    checked(moving, NOW - 10 * DAY, NOW, "down")
    moved(moving, web.pk, NOW - 20 * DAY)
    moved(moving, erp.pk, NOW - 10 * DAY - 5 * HOUR)

    changed = public("changed", NOW - 5 * DAY - 7 * HOUR)
    checked(changed, NOW - 5 * DAY, NOW - 2 * DAY)
    interval_changed_at(changed, 3600, NOW - 2 * DAY)
    checked(Monitor.objects.get(pk=changed.pk), NOW - 2 * DAY, NOW, "down")

    back = public("back", long_ago)
    checked(back, NOW - 40 * DAY, NOW - 30 * DAY, "down")
    deleted_at(back, NOW - 30 * DAY)
    restored_at(back, NOW - 4 * DAY)
    checked(back, NOW - 4 * DAY, NOW)

    public("never checked", NOW - 9 * DAY)

    private = alive_from(create_monitor(name="private", interval_s=900), long_ago)
    checked(private, NOW - 9 * DAY, NOW, "down")
    gone = public("gone", long_ago)
    checked(gone, NOW - 9 * DAY, NOW - DAY, "down")
    deleted_at(gone, NOW - DAY)


def summed_up_as_v0_2_0_did() -> None:
    CheckHour.objects.update(
        judged_ms=None, maintenance_ms=None, degraded_ms=None, down_ms=None
    )


def day_by_day(monitor: Monitor) -> dict[str, Any]:
    days = uptime.time_per_day(Q(pk=monitor.pk), status_page.WINDOW_DAYS, NOW)
    counts = uptime.totals(Q(monitor=monitor), status_page.WINDOW_DAYS, NOW)
    figures = uptime.summarise(
        counts.get(monitor.pk), uptime.in_all(days.get(monitor.pk))
    )
    return {
        name: figures[name]
        for name in (
            "uptime_percent",
            "maintenance_percent",
            "p95_latency_ms",
            "coverage_percent",
            "unobserved_minutes",
        )
    }


def store_days(now: datetime = NOW) -> None:
    while daily.roll_up_days(now):
        pass


def days_behind(days: int) -> Callable[[], None]:
    """The hourly job has stored days until `days` ago, as after an upgrade."""
    return lambda: store_days(NOW - days * DAY)


STORED = {
    "days": store_days,
    "days until a month ago": days_behind(30),
    "days until before the window": days_behind(91),
    "days until its first": days_behind(88),
}


@pytest.mark.parametrize("stage", ["raw", "hours", "waiting for estimates", *STORED])
def test_the_page_says_what_each_monitors_days_add_up_to(stage):
    an_organization_with_every_kind_of_time()
    if stage != "raw":
        retention.roll_up(NOW)
        retention.prune(NOW)
    if stage in STORED:
        STORED[stage]()
        assert daily.rolled_until() is not None
    if stage == "waiting for estimates":
        summed_up_as_v0_2_0_did()
        assert estimates.first_missing() is not None

    page = status_page.build_status_page(NOW)

    shown = {entry["name"]: entry for entry in page["monitors"]}
    assert set(shown) == {
        "steady", "troubled", "moving", "changed", "back", "never checked"
    }  # fmt: skip
    for monitor in Monitor.objects.filter(is_public=True):
        expected = day_by_day(monitor)
        entry = shown[monitor.name]
        assert {name: entry[name] for name in expected} == expected, monitor.name


@pytest.mark.parametrize("rolled", [False, True], ids=["raw", "rolled"])
def test_the_exact_time_is_the_days_added_up(rolled):
    an_organization_with_every_kind_of_time()
    if rolled:
        retention.roll_up(NOW)
        retention.prune(NOW)
    public = Q(is_public=True)

    in_all = uptime.time_in_all(public, status_page.WINDOW_DAYS, NOW)

    days = uptime.time_per_day(public, status_page.WINDOW_DAYS, NOW)
    assert len(days) == 6
    assert in_all == {pk: uptime.in_all(of_one) for pk, of_one in days.items()}


# --- stored days (docs/adr/0072) -----------------------------------------------------


def shown(of: Q, now: datetime = NOW) -> dict[int, tuple[uptime.Time, float | None]]:
    return {
        pk: (figures.time, figures.p95_latency_ms)
        for pk, figures in status_figures.figures(of, 90, now).items()
    }


def read_without_days(
    of: Q, now: datetime = NOW
) -> dict[int, tuple[uptime.Time, float | None]]:
    time = uptime.time_per_day(of, 90, now)
    totals = uptime.totals(Q(monitor__in=Monitor.objects.filter(of)), 90, now)
    return {
        pk: (
            uptime.in_all(time.get(pk)),
            totals[pk].p95_latency_ms if pk in totals else None,
        )
        for pk in {*time, *totals}
    }


@pytest.mark.parametrize("seed", range(12))
def test_few_checks_far_apart_read_the_same_from_days(seed):
    """At random moments and latencies, so that one lost or read twice moves the p95."""
    r = Random(seed)
    now = NOW - timedelta(minutes=r.randrange(24 * 60))
    for name in ("one", "two", "three"):
        monitor = public(name, now - 95 * DAY, interval_s=r.choice([900, 86_400]))
        Check.objects.bulk_create(
            Check(
                monitor=monitor,
                checked_at=now - timedelta(minutes=r.randrange(93 * 24 * 60)),
                outcome=r.choice(["up", "up", "degraded", "down", "invalid"]),
                latency_ms=round(1.1 ** r.uniform(10, 100)),
            )
            for _ in range(r.randrange(1, 60))
        )
    retention.roll_up(now)
    retention.prune(now)
    store_days(now)
    assert daily.rolled_until() is not None

    assert shown(Q(), now) == read_without_days(Q(), now)


def test_the_p95_is_exact_while_the_raw_checks_are_kept_as_long(settings):
    """As the uptime endpoint's: buckets only for a window longer than the checks."""
    settings.PULSE_RAW_CHECK_DAYS = 120
    monitored(2, days=85)
    retention.roll_up(NOW)
    store_days()

    exact = {
        pk: totals.p95_latency_ms for pk, totals in uptime.totals(Q(), 90, NOW).items()
    }
    assert {pk: p95 for pk, (_, p95) in shown(Q()).items()} == exact


def test_a_stored_day_is_read_and_not_its_hours():
    monitored(2, days=85)
    store_days()
    before = shown(Q())

    CheckHour.objects.filter(hour__date=NOW.date() - 40 * DAY).delete()

    assert shown(Q()) == before


def test_the_page_takes_ten_queries_once_days_are_stored(django_assert_num_queries):
    monitored(3, days=85)
    store_days()

    # how far days are stored, the stored days, for the hours before them and for those
    # after whether one waits for its estimate and the time, the latencies, the open
    # incidents, the latest incidents, the monitors
    with django_assert_num_queries(10):
        status_page.build_status_page(NOW)


# --- what a build keeps in memory ---------------------------------------------------


def rows_read_by_a_build() -> int:
    """The rows every query of one build hands to Python."""
    read = 0

    def counting(execute, sql, params, many, context):
        nonlocal read
        result = execute(sql, params, many, context)
        read += context["cursor"].rowcount
        return result

    with connection.execute_wrapper(counting):
        status_page.build_status_page(NOW)
    return read


def monitored(count: int, days: int) -> None:
    for n in range(count):
        monitor = public(f"m{n}", NOW - days * DAY, interval_s=21_600)
        checked(monitor, NOW - days * DAY, NOW)
    retention.roll_up(NOW)
    retention.prune(NOW)


def test_a_longer_history_hands_python_no_more_rows():
    monitored(3, days=10)
    after_ten_days = rows_read_by_a_build()
    Monitor.objects.all().delete()
    CheckHour.objects.all().delete()

    monitored(3, days=85)

    assert rows_read_by_a_build() == after_ten_days


def test_each_monitor_adds_the_same_few_rows():
    rows = []
    for count in (2, 4, 8):
        Monitor.objects.all().delete()
        CheckHour.objects.all().delete()
        monitored(count, days=30)
        rows.append(rows_read_by_a_build())

    two, four, eight = rows
    a_monitor = (four - two) / 2
    assert eight - four == 4 * a_monitor
    # its counts, its time, itself, and one row for each of its 7 latencies, summed up
    # and since
    assert a_monitor <= 3 + 2 * 7
