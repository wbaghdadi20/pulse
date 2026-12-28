"""The status page's figures, from stored days where there are, against the same time
read day by day from hours and checks and added up here (docs/adr/0065, part 2, and
docs/adr/0009, amended 2026-12-27)."""

from collections.abc import Callable, Iterable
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
from monitors.models import Check, CheckDay, CheckHour, Monitor
from tests.conftest import PUBLIC_SINCE, create_monitor, create_team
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


def published(monitor: Monitor, is_public: bool) -> None:
    Monitor.objects.filter(pk=monitor.pk).update(
        is_public=is_public, public_since=PUBLIC_SINCE if is_public else None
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


# --- stored days (docs/adr/0009, amended 2026-12-27) ---------------------------------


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


@pytest.mark.parametrize("seed", range(12))
def test_whatever_happened_to_the_monitors_days_read_the_same(seed):
    """Monitors deleted and restored, private ones, changed intervals, days nobody was
    monitored on, checks of today, and days stored until any day of the window."""
    r = Random(seed)
    now = NOW - timedelta(minutes=r.randrange(24 * 60))
    for n in range(r.choice([1, 4])):
        born = now - r.uniform(20, 100) * DAY
        monitor = public(f"m{n}", born, interval_s=r.choice([3600, 21_600]))
        for start, days in ((born, 100), (now - 20 * HOUR, 1)):
            for part in range(int(days * r.uniform(0.2, 1))):
                moment = start + (part + r.random()) * DAY
                if moment < now:
                    outcome = r.choice(["up", "up", "degraded", "down", "invalid"])
                    Check.objects.create(
                        monitor=monitor,
                        checked_at=moment,
                        outcome=outcome,
                        latency_ms=round(1.1 ** r.uniform(10, 100)),
                        during_maintenance=r.random() < 0.1,
                    )
        moments = sorted(born + r.random() * (now - born) for _ in range(3))
        if r.random() < 0.7:
            deleted_at(monitor, moments[0])
            restored_at(monitor, moments[1])
        if r.random() < 0.5:
            interval_changed_at(monitor, 1800, moments[2])
        if r.random() < 0.3:
            published(monitor, False)
    retention.roll_up(now)
    retention.prune(now)
    store_days(now - r.choice([0, r.randrange(60)]) * DAY)

    everyone, on_the_page = Q(), Q(is_public=True)
    assert shown(everyone, now) == read_without_days(everyone, now)
    assert shown(on_the_page, now) == read_without_days(on_the_page, now)


def test_days_nobody_was_monitored_on_leave_no_gap_in_the_figures():
    """The only monitor was deleted for a month: those days have no row."""
    monitor = public("only", NOW - 80 * DAY)
    checked(monitor, NOW - 80 * DAY, NOW - 50 * DAY, "down")
    deleted_at(monitor, NOW - 50 * DAY)
    restored_at(monitor, NOW - 20 * DAY)
    checked(monitor, NOW - 20 * DAY, NOW)
    retention.roll_up(NOW)
    store_days()
    stored = set(CheckDay.objects.values_list("day", flat=True))
    assert (NOW - 35 * DAY).date() not in stored
    assert {(NOW - 60 * DAY).date(), (NOW - 5 * DAY).date()} <= stored

    assert shown(Q()) == read_without_days(Q())


def job_ran(days_ago: Iterable[int]) -> None:
    """The hourly job's runs, each on the day so many days ago."""
    for days in days_ago:
        retention.roll_up(NOW - days * DAY)
        daily.roll_up_days(NOW - days * DAY)


@pytest.mark.parametrize("alone", [True, False], ids=["alone", "beside another"])
@pytest.mark.parametrize(
    "runs",
    [
        range(44, -1, -1),
        [*range(38, 0, -7), 0],
        [28, 3, 0, 0],
        [0, 0],
    ],
    ids=["every day", "every week", "in the middle of the gap", "after the restore"],
)
def test_checks_made_while_a_monitor_was_deleted_count_in_nothing(alone, runs):
    """The previous release still checks one. Whichever days a run of the hourly job
    stores together, and whether it ran before the restore or after."""
    monitor = public("back", NOW - 45 * DAY, interval_s=21_600)
    if not alone:
        checked(public("other", NOW - 45 * DAY, 21_600), NOW - 45 * DAY, NOW)
    checked(monitor, NOW - 45 * DAY, NOW - 40 * DAY)
    deleted_at(monitor, NOW - 40 * DAY)
    for days_ago in (30, 12):
        Check.objects.bulk_create(
            Check(
                monitor=monitor,
                checked_at=NOW - days_ago * DAY + n * timedelta(minutes=5),
                outcome=("up", "down", "invalid")[n % 3],
                latency_ms=9_000,
            )
            for n in range(100)
        )
    checked(monitor, NOW - 5 * DAY, NOW)
    before = [days for days in runs if days > 5]
    job_ran(before)
    restored_at(monitor, NOW - 5 * DAY)
    job_ran(days for days in runs if days <= 5)
    assert daily.rolled_until() == (NOW - DAY).date()

    of_it = Q(pk=monitor.pk)
    ((time, p95),) = shown(of_it).values()
    assert shown(of_it) == read_without_days(of_it)
    assert p95 is not None
    assert p95 < 400  # the slowest it was checked with while it lived: 340
    totals = uptime.totals(Q(monitor=monitor), 90, NOW)[monitor.pk]
    assert (totals.checks, totals.invalid_checks) == (40, 0)
    assert time.checks_due == 40
    days = CheckDay.objects.filter(monitor_id=monitor.pk)
    assert sum(days.values_list("checks", flat=True)) <= 40
    assert not days.filter(
        day__gt=(NOW - 40 * DAY).date(), day__lt=(NOW - 5 * DAY).date()
    ).exists()


@pytest.mark.parametrize("raw_left", [True, False], ids=["measured", "estimated"])
def test_hours_v0_2_0_summed_up_while_a_monitor_was_deleted_are_in_no_day(raw_left):
    """After a rollback: with their raw checks they are summed up again, to nothing."""
    monitor = public("back", NOW - 20 * DAY, interval_s=3600)
    other = public("other", NOW - 20 * DAY, interval_s=3600)
    checked(other, NOW - 20 * DAY, NOW)
    checked(monitor, NOW - 20 * DAY, NOW, "down")
    retention.roll_up(NOW)
    summed_up_as_v0_2_0_did()
    deleted_at(monitor, NOW - 15 * DAY)
    restored_at(monitor, NOW - 5 * DAY)
    if not raw_left:
        Check.objects.filter(checked_at__lt=NOW - 2 * DAY).delete()

    retention.roll_up(NOW)
    while estimates.fill():
        pass
    store_days()

    in_the_gap = {"gt": NOW - 15 * DAY, "lt": NOW - 5 * DAY - HOUR}
    days = {f"day__{side}": moment.date() for side, moment in in_the_gap.items()}
    hours = {f"hour__{side}": moment for side, moment in in_the_gap.items()}
    assert CheckDay.objects.filter(monitor_id=other.pk, **days).count() == 9
    assert not CheckDay.objects.filter(monitor_id=monitor.pk, **days).exists()
    if raw_left:
        summed = CheckHour.objects.filter(monitor=monitor, **hours)
        assert set(summed.values_list("checks", "judged_ms")) == {(0, 0)}


def test_yesterday_counts_the_same_before_and_after_it_is_stored():
    """Until five past midnight it cannot be, and until the next hourly run it is not."""
    midnight = NOW.replace(hour=0, minute=0)
    monitor = public("steady", midnight - 40 * DAY)
    checked(monitor, midnight - 40 * DAY, midnight - 12 * HOUR)
    checked(monitor, midnight - 12 * HOUR, midnight + HOUR, "down")
    just_after = midnight + timedelta(minutes=3)
    retention.roll_up(just_after)
    store_days(just_after)
    assert daily.rolled_until() == (midnight - 2 * DAY).date()

    assert shown(Q(), just_after) == read_without_days(Q(), just_after)

    later = midnight + timedelta(minutes=10)
    before = shown(Q(), later)
    retention.roll_up(later)
    store_days(later)
    assert daily.rolled_until() == (midnight - DAY).date()
    assert shown(Q(), later) == before


def test_a_check_saved_after_its_day_was_stored_changes_nothing():
    """Nor would it without stored days: its hour is summed up already."""
    monitored(1, days=30)
    store_days()
    before = shown(Q())

    Check.objects.create(
        monitor=Monitor.objects.get(),
        checked_at=NOW - 3 * DAY,
        outcome="down",
        latency_ms=30_000,
    )
    retention.roll_up(NOW)
    store_days()

    assert shown(Q()) == before == read_without_days(Q())


def test_a_monitor_private_for_a_while_is_back_with_all_its_days():
    monitored(2, days=30)
    before = shown(Q())
    monitor = Monitor.objects.get(name="m0")
    published(monitor, False)
    store_days()
    (left,) = status_page.build_status_page(NOW)["monitors"]
    assert left["name"] == "m1"

    published(monitor, True)

    assert shown(Q(is_public=True)) == before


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
