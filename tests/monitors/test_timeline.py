"""The time each check stands for, stored per hour by the roll-up (docs/adr/0065,
part 2): the worked examples and the boundary cases on a real Postgres, and random
histories against a second, plain-Python reading of the rule."""

import random
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models import Sum
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import estimates, folding, retention, timeline
from monitors.models import (
    MAX_INTERVAL_S,
    Check,
    CheckHour,
    Monitor,
    MonitorIntervalPeriod,
)
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import (
    alive_from,
    counted_again,
    deleted_at,
    interval_changed_at,
    restored_at,
)

pytestmark = pytest.mark.django_db

LONG_AGO = datetime(2026, 10, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
TENTH = "2026-11-10T"


def at(moment: str) -> datetime:
    return datetime.fromisoformat(moment).replace(tzinfo=UTC)


@dataclass(frozen=True)
class Time:
    """Seconds, as check_hours holds them."""

    judged: float = 0
    down: float = 0
    degraded: float = 0
    maintenance: float = 0


def alive(interval_s: int, since: datetime = LONG_AGO) -> Monitor:
    return alive_from(create_monitor(interval_s=interval_s), since)


EVERY = """
INSERT INTO checks (monitor_id, checked_at, outcome, latency_ms, during_maintenance)
SELECT %s, checked_at, %s, 100, %s
FROM generate_series(%s::timestamptz, %s::timestamptz - interval '1 microsecond',
                     make_interval(secs => %s)) WITH ORDINALITY AS due (checked_at, n)
WHERE n <> ALL(%s::bigint[])
"""


def every(
    monitor: Monitor,
    seconds: int,
    start: str,
    end: str,
    outcome: str = "up",
    *,
    maintenance: bool = False,
    lost: tuple[int, ...] = (),
) -> None:
    """A check every `seconds` from `start`, before `end`, without the `lost` ones,
    counted from 1."""
    with connection.cursor() as cursor:
        cursor.execute(
            EVERY,
            [monitor.pk, outcome, maintenance, at(start), at(end), seconds, [*lost]],
        )


def one(
    monitor: Monitor, moment: str, outcome: str = "up", *, maintenance: bool = False
) -> Check:
    return Check.objects.create(
        monitor=monitor,
        checked_at=at(moment),
        outcome=outcome,
        latency_ms=100,
        during_maintenance=maintenance,
    )


def roll_up(until: str) -> None:
    retention.roll_up(at(until) + retention.SETTLE)


def time_between(monitor: Monitor, start: str, end: str) -> Time:
    sums = CheckHour.objects.filter(
        monitor=monitor, hour__gte=at(start), hour__lt=at(end)
    ).aggregate(
        judged=Sum("judged_ms", default=0),
        down=Sum("down_ms", default=0),
        degraded=Sum("degraded_ms", default=0),
        maintenance=Sum("maintenance_ms", default=0),
    )
    return Time(**{name: ms / 1000 for name, ms in sums.items()})


def hours(monitor: Monitor) -> dict[str, Time]:
    """Without the hours whose time is not known yet."""
    return {
        f"{row.hour:%dT%H}": Time(
            *(
                (ms or 0) / 1000
                for ms in (
                    row.judged_ms,
                    row.down_ms,
                    row.degraded_ms,
                    row.maintenance_ms,
                )
            )
        )
        for row in CheckHour.objects.filter(
            monitor=monitor, judged_ms__isnull=False
        ).order_by("hour")
    }


# --- the worked examples ------------------------------------------------------------


def test_1a_a_two_hour_outage_in_a_month_at_60_s():
    monitor = alive(60)
    every(monitor, 60, "2026-11-01", "2026-11-10")
    every(monitor, 60, "2026-11-10", TENTH + "02:00", "down")
    every(monitor, 60, TENTH + "02:00", "2026-12-01")

    roll_up("2026-12-01")

    assert time_between(monitor, "2026-11-01", "2026-12-01") == Time(
        judged=30 * 86_400, down=7200
    )


def test_1b_a_shorter_interval_afterwards_does_not_shrink_the_outage():
    monitor = alive(60)
    interval_changed_at(monitor, 10, at("2026-11-11"))
    every(monitor, 60, "2026-11-01", "2026-11-10")
    every(monitor, 60, "2026-11-10", TENTH + "02:00", "down")
    every(monitor, 60, TENTH + "02:00", "2026-11-11")
    every(monitor, 10, "2026-11-11", "2026-12-01")

    roll_up("2026-12-01")

    assert time_between(monitor, "2026-11-01", "2026-12-01") == Time(
        judged=30 * 86_400, down=7200
    )


def test_2_half_a_day_down_is_half_the_time_whatever_the_intervals():
    monitor = alive(60)
    interval_changed_at(monitor, 900, at(TENTH + "12:00"))
    every(monitor, 60, "2026-11-10", TENTH + "12:00")
    every(monitor, 900, TENTH + "12:00", "2026-11-11", "down")

    roll_up("2026-11-11")

    assert time_between(monitor, "2026-11-10", "2026-11-11") == Time(
        judged=86_400, down=43_200
    )


def test_3_one_check_in_sixty_judges_70_seconds_of_each_hour():
    monitor = alive(60)
    every(monitor, 3600, "2026-11-10", "2026-11-11")

    roll_up("2026-11-11")

    assert time_between(monitor, "2026-11-10", "2026-11-11") == Time(judged=24 * 70)


def test_4_a_lost_check_costs_its_interval_less_the_grace():
    monitor = alive(60)
    every(monitor, 60, TENTH + "10:00", TENTH + "11:00", lost=(31,))

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=3550)}


def test_5_a_longer_interval_leaves_no_gap():
    monitor = alive(60)
    interval_changed_at(monitor, 3600, at(TENTH + "10:00:30"))
    every(monitor, 60, TENTH + "09:00", TENTH + "10:01")
    every(monitor, 3600, TENTH + "10:01", TENTH + "13:00")

    roll_up(TENTH + "13:00")

    assert time_between(monitor, TENTH + "09:00", TENTH + "13:00") == Time(
        judged=4 * 3600
    )


def test_6_a_shorter_interval_leaves_no_gap():
    monitor = alive(3600)
    interval_changed_at(monitor, 60, at(TENTH + "10:30"))
    every(monitor, 3600, TENTH + "09:00", TENTH + "10:30")
    every(monitor, 60, TENTH + "10:30:08", TENTH + "13:00")

    roll_up(TENTH + "13:00")

    assert time_between(monitor, TENTH + "09:00", TENTH + "13:00") == Time(
        judged=4 * 3600
    )


def test_7_the_days_a_monitor_was_deleted_hold_no_time():
    """Restored, it counts from one grace later, whenever its first check came."""
    monitor = alive(60)
    every(monitor, 60, "2026-11-01", TENTH + "12:00")
    deleted_at(monitor, at(TENTH + "12:00"))
    restored_at(monitor, at("2026-11-30T12:00"))
    every(monitor, 60, "2026-11-30T12:00:05", "2026-12-01")

    roll_up("2026-12-01")

    assert time_between(monitor, "2026-11-01", "2026-12-01") == Time(
        judged=14_400 * 60 - 10
    )
    assert max(h for h in hours(monitor) if h < "30") == "10T11"


def test_8_a_daily_checks_failure_is_split_between_its_two_days():
    monitor = alive(86_400)
    every(monitor, 86_400, "2026-11-08T18:00", "2026-11-13")
    Check.objects.filter(checked_at=at(TENTH + "18:00")).update(outcome="down")

    roll_up("2026-11-13")

    days = {}
    for day in range(9, 13):
        start = date(2026, 11, day)
        found = time_between(
            monitor, start.isoformat(), (start + timedelta(days=1)).isoformat()
        )
        days[day] = (found.judged / 3600, found.down / 3600)
    assert days == {9: (24, 0), 10: (24, 6), 11: (24, 18), 12: (24, 0)}


def test_9_maintenance_is_apart_and_an_invalid_check_leaves_unknown_time():
    monitor = alive(60)
    every(monitor, 60, TENTH + "09:00", TENTH + "10:00")
    every(monitor, 60, TENTH + "10:00", TENTH + "10:30", "down", maintenance=True)
    every(monitor, 60, TENTH + "10:30", TENTH + "11:00")
    one(monitor, TENTH + "11:00", "invalid")
    every(monitor, 60, TENTH + "11:01", TENTH + "12:00")

    roll_up(TENTH + "12:00")

    assert hours(monitor) == {
        "10T09": Time(judged=3600),
        "10T10": Time(judged=1800, maintenance=1800),
        "10T11": Time(judged=3540),
    }


def test_10_a_new_monitor_counts_from_one_grace_after_its_creation():
    monitor = alive(60, at(TENTH + "10:58:30"))
    every(monitor, 60, TENTH + "10:58:38", TENTH + "11:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=80)}


def test_11_thirty_minutes_without_workers_are_unknown():
    monitor = alive(60)
    every(monitor, 60, TENTH + "10:00", TENTH + "10:20")
    every(monitor, 60, TENTH + "10:50", TENTH + "11:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=1810)}


# --- the boundary cases -------------------------------------------------------------


def test_a_slow_response_is_judged_time_counted_as_slow_too():
    monitor = alive(60)
    every(monitor, 60, TENTH + "10:00", TENTH + "10:15", "degraded")
    every(monitor, 60, TENTH + "10:15", TENTH + "10:20", "down")
    every(monitor, 60, TENTH + "10:20", TENTH + "11:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=3600, down=300, degraded=900)}


def test_a_slot_that_crosses_hours_is_cut_at_each_and_gives_rows_without_checks():
    monitor = alive(7200)
    one(monitor, TENTH + "10:30", "down")

    roll_up(TENTH + "14:00")

    assert hours(monitor) == {
        "10T10": Time(judged=1800, down=1800),
        "10T11": Time(judged=3600, down=3600),
        "10T12": Time(judged=1810, down=1810),
    }
    assert list(CheckHour.objects.order_by("hour").values_list("checks")) == [
        (1,),
        (0,),
        (0,),
    ]


def test_a_slot_that_crosses_two_runs_is_the_same_as_in_one():
    monitor = alive(7200)
    one(monitor, TENTH + "10:30", "down")

    roll_up(TENTH + "11:00")
    roll_up(TENTH + "12:00")
    roll_up(TENTH + "14:00")

    assert hours(monitor) == {
        "10T10": Time(judged=1800, down=1800),
        "10T11": Time(judged=3600, down=3600),
        "10T12": Time(judged=1810, down=1810),
    }


@pytest.mark.parametrize(
    ("late", "judged"), [(0, 3600), (10, 3600), (11, 3599), (45, 3565)]
)
def test_a_late_check_costs_only_what_passes_the_grace(late, judged):
    monitor = alive(60)
    every(monitor, 60, TENTH + "10:00", TENTH + "10:30")
    one(monitor, f"{TENTH}10:30:{late:02d}")
    every(monitor, 60, TENTH + "10:31", TENTH + "11:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=judged)}


def test_the_grace_is_at_most_half_the_interval():
    monitor = alive(10)
    one(monitor, TENTH + "10:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=15)}


def test_an_hour_a_daily_check_covers_only_through_the_grace():
    """Due at 10:00 and 8 seconds late: from 10:00 to 10:00:08 the day before's check
    still stands, so the newest check is looked for as far back as its slot can be."""
    monitor = alive(86_400)
    one(monitor, "2026-11-09T09:59:57", "down")
    roll_up(TENTH + "10:00")
    one(monitor, TENTH + "10:00:05")

    roll_up(TENTH + "11:00")

    assert hours(monitor)["10T10"] == Time(judged=3600, down=5)


def test_a_slot_stops_at_the_deletion_and_a_check_from_before_never_covers_the_restore():
    monitor = alive(7200)
    one(monitor, TENTH + "10:00")
    deleted_at(monitor, at(TENTH + "10:20"))
    restored_at(monitor, at(TENTH + "10:40"))
    one(monitor, TENTH + "11:30")

    roll_up(TENTH + "12:00")

    assert hours(monitor) == {"10T10": Time(judged=1200), "10T11": Time(judged=1800)}


def test_a_shorter_interval_does_not_shorten_a_slot_already_begun():
    """The workers stop at the change: the hourly check keeps the time it stood for."""
    monitor = alive(3600)
    one(monitor, TENTH + "10:00")
    interval_changed_at(monitor, 60, at(TENTH + "10:10"))

    roll_up(TENTH + "12:00")

    assert hours(monitor) == {"10T10": Time(judged=3600), "10T11": Time(judged=10)}


def test_a_longer_interval_does_not_lengthen_a_slot_already_begun():
    monitor = alive(60)
    one(monitor, TENTH + "10:00")
    interval_changed_at(monitor, 3600, at(TENTH + "10:00:30"))

    roll_up(TENTH + "12:00")

    assert hours(monitor) == {"10T10": Time(judged=70)}


def test_an_old_manual_check_splits_a_slot_and_changes_no_weight():
    monitor = alive(600)
    every(monitor, 600, TENTH + "10:00", TENTH + "11:00")
    one(monitor, TENTH + "10:03")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=3600)}


def test_of_two_checks_at_one_moment_the_last_stored_stands():
    """At the top of an hour, so it is read both as a check and as a carry-in."""
    monitor = alive(7200)
    one(monitor, TENTH + "10:59:59.999999", "up")
    one(monitor, TENTH + "10:59:59.999999", "down")

    roll_up(TENTH + "11:00")
    roll_up(TENTH + "12:00")

    assert hours(monitor)["10T11"] == Time(judged=3600, down=3600)


def test_two_checks_in_one_millisecond_keep_their_order():
    monitor = alive(3600)
    one(monitor, TENTH + "10:00:00.000900", "down")
    one(monitor, TENTH + "10:00:00.000100", "up")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=3600, down=3600)}


def test_a_check_dated_before_its_monitor_counts_and_stands_for_no_time():
    monitor = alive(60, at(TENTH + "12:00"))
    one(monitor, TENTH + "10:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time()}
    assert CheckHour.objects.get().checks == 1


def test_all_time_in_a_maintenance_window_is_maintenance_time_whatever_the_outcome():
    monitor = alive(900)
    for minute, outcome in ((0, "up"), (15, "down"), (30, "degraded"), (45, "invalid")):
        one(monitor, f"{TENTH}10:{minute:02d}", outcome, maintenance=True)

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(maintenance=3600)}


def test_an_hour_no_check_stands_for_has_no_row():
    monitor = alive(60)
    one(monitor, TENTH + "10:00")
    one(monitor, TENTH + "12:00")

    roll_up(TENTH + "13:00")

    assert list(hours(monitor)) == ["10T10", "10T12"]


def test_a_monitor_that_predates_the_history_counts_from_its_creation():
    """Its first period starts at the migration; its creation says the rest."""
    monitor = alive(60)
    MonitorIntervalPeriod.objects.update(since=at(TENTH + "10:30"))
    every(monitor, 60, TENTH + "10:00", TENTH + "11:00")

    roll_up(TENTH + "11:00")

    assert hours(monitor) == {"10T10": Time(judged=3600)}


def test_the_longest_slot_is_that_of_the_longest_interval():
    assert timedelta(seconds=MAX_INTERVAL_S + 10) == timeline.LONGEST_SLOT


# --- random histories, against a second reading of the rule -------------------------

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
START = datetime(2026, 11, 2, tzinfo=UTC)
Period = tuple[int, int, int | None]  # interval in seconds, since, until
Seen = tuple[int, str, bool]  # moment, outcome, in maintenance


def moment(ms: int) -> datetime:
    return START + timedelta(milliseconds=ms)


def grace(interval_s: int) -> int:
    return min(10_000, interval_s * 500)


def a_history(r: random.Random) -> tuple[int, list[Period], list[Seen]]:
    """Up to five days, in ms from START: the hour's top it ends at, periods long and
    short that touch or leave a gap, and checks that are late, early or lost."""
    now = r.randint(1, 5 * 24) * HOUR_MS
    since = r.randint(0, now // 2)
    periods: list[Period] = []
    checks: dict[int, Seen] = {}
    while since < now:
        interval = r.choice([10, 15, 60, 300, 3600, 5400, 7200, 86_400])
        # Some periods begin and end inside one hour, one after another.
        end = min(now, since + r.randint(1, r.choice([2 * DAY_MS, HOUR_MS // 3])))
        periods.append((interval, since, None if end >= now else end))
        # A short interval over a long period would be thousands of checks: sparse.
        step = max(interval, 600) if end - since > DAY_MS // 8 else interval
        at_ms = since + r.randint(0, 12_000)
        while at_ms < end:
            if r.random() < 0.85:
                outcome = r.choice(["up"] * 6 + ["down", "degraded", "invalid"])
                checks[at_ms] = (at_ms, outcome, r.random() < 0.1)
            at_ms += step * 1000 + r.randint(-3000, 12_000)
        gap = r.choice([DAY_MS, HOUR_MS // 3])
        since = end if r.random() < 0.6 else end + r.randint(1, gap)
    return now, periods, sorted(checks.values())


def slots(
    now: int, periods: list[Period], checks: list[Seen]
) -> Iterator[tuple[int, int, str, bool]]:
    """What each check stands for, check by check: from, until, its outcome and
    whether it was in maintenance."""
    for n, (began, outcome, in_maintenance) in enumerate(checks):
        index = next(
            i
            for i, (_, since, until) in enumerate(periods)
            if since <= began < (now if until is None else until)
        )
        interval = periods[index][0]
        first = last = index
        while first and periods[first - 1][2] == periods[first][1]:
            first -= 1
        while last + 1 < len(periods) and periods[last][2] == periods[last + 1][1]:
            last += 1
        ends = periods[last][2]
        stop = min(
            now if ends is None else ends,
            began + interval * 1000 + grace(interval),
            checks[n + 1][0] if n + 1 < len(checks) else now,
        )
        start = max(began, periods[first][1] + grace(periods[first][0]))
        if start < stop:
            yield start, stop, outcome, in_maintenance


def expected(
    now: int, periods: list[Period], checks: list[Seen]
) -> dict[datetime, tuple[int, int, int, int]]:
    """Judged, down, slow and maintenance ms per hour."""
    found: dict[int, Counter[str]] = {}
    for start, stop, outcome, in_maintenance in slots(now, periods, checks):
        while start < stop:
            hour = start // HOUR_MS
            cut = min(stop, (hour + 1) * HOUR_MS)
            time = found.setdefault(hour, Counter())
            if in_maintenance:
                time["maintenance"] += cut - start
            elif outcome != "invalid":
                time["judged"] += cut - start
                time[outcome] += cut - start
            start = cut
    return {
        moment(hour * HOUR_MS): (
            time["judged"],
            time["down"],
            time["degraded"],
            time["maintenance"],
        )
        for hour, time in found.items()
        if any(time.values())
    }


def stored(monitor: Monitor) -> dict[datetime, tuple[int, int, int, int]]:
    rows = CheckHour.objects.filter(monitor=monitor).values_list(
        "hour", "judged_ms", "down_ms", "degraded_ms", "maintenance_ms"
    )
    return {hour: tuple(time) for hour, *time in rows if any(time)}  # type: ignore[misc]


MANY_CHANGES = """
INSERT INTO monitor_interval_periods (monitor_id, interval_s, since, until, counts_from)
SELECT %s, 60 + n %% 2, since, lead(since) OVER (ORDER BY n), min(since) OVER ()
FROM (
    SELECT n, %s::timestamptz + n * %s::interval AS since
    FROM generate_series(0, 19999) AS n
) AS changes
"""
# What makes Postgres expect few periods per monitor, the busy one's included.
OTHERS = """
INSERT INTO monitors (name, url, method, interval_s, timeout_s, is_public, created_at,
                      next_check_at)
SELECT 'other ' || n, 'http://target:8000/', 'GET', 60, 5, false, '2026-10-01Z',
       '2026-10-01Z'
FROM generate_series(1, 500) AS n
"""
CHANGES_OF_OTHERS = """
INSERT INTO monitor_interval_periods (monitor_id, interval_s, since, until, counts_from)
SELECT id, 60 + n %% 2, '2026-10-01Z'::timestamptz + n * interval '2 days',
       CASE WHEN n < 19 THEN '2026-10-01Z'::timestamptz + (n + 1) * interval '2 days' END,
       '2026-10-01Z'
FROM monitors, generate_series(0, 19) AS n
WHERE id <> %s
"""


def rows_read(node: dict[str, Any]) -> int:
    """By every step of a plan, the rows it threw away included. Not from checks: there
    are too few here for Postgres to use their index. Nor from an index into a bitmap:
    the heap scan above it has the same rows, less those deleted in this transaction."""
    if (
        node.get("Relation Name") == "checks"
        or node["Node Type"] == "Bitmap Index Scan"
    ):
        return 0
    here = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
    here += node.get("Rows Removed by Join Filter", 0)
    return int(here * node["Actual Loops"]) + sum(map(rows_read, node.get("Plans", [])))


@pytest.mark.parametrize(
    ("first", "every_", "at_most"),
    [("2026-10-01", "2 minutes", 40_000), ("2026-11-09T12:00", "4 seconds", 600_000)],
    ids=["old ones are not read", "each is read a few times, not once per check"],
)
def test_very_many_interval_changes_cost_little(first, every_, at_most):
    """A client can make hundreds of thousands. Comparing each with each of the 360
    checks would read 7 million rows here."""
    monitor = alive(10)
    every(monitor, 10, TENTH + "10:00", TENTH + "11:00")
    with connection.cursor() as cursor:
        cursor.execute(OTHERS)
        cursor.execute("DELETE FROM monitor_interval_periods")
        cursor.execute(CHANGES_OF_OTHERS, [monitor.pk])
        cursor.execute(MANY_CHANGES, [monitor.pk, at(first), every_])
        cursor.execute("ANALYZE monitor_interval_periods")
        cursor.execute(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + retention.ROLL_UP,
            {"start": at(TENTH + "10:00"), "until": at(TENTH + "11:00")},
        )
        (([plan],),) = cursor.fetchall()

    assert rows_read(plan["Plan"]) < at_most


@hypothesis_settings(deadline=None, max_examples=60)
@given(seed=st.integers(0, 2**32), kept_days=st.sampled_from([1, 7]))
def test_any_history_gives_the_same_hours_however_it_is_rolled_up(seed, kept_days):
    r = random.Random(seed)
    now, periods, checks = a_history(r)
    want = expected(now, periods, checks)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.conf.settings.PULSE_RAW_CHECK_DAYS", kept_days)
        for runs in (1, r.randint(2, 6)):
            monitor = with_history(periods, checks)
            ends = sorted(r.randint(0, now // HOUR_MS) for _ in range(runs - 1))
            for hour in (*ends, now // HOUR_MS):
                run_at = moment(hour * HOUR_MS) + retention.SETTLE
                retention.roll_up(run_at)
                retention.prune(run_at)
            assert stored(monitor) == want

            # An hour of v0.2.0's in the same organization: estimating it must add
            # nothing to what was measured.
            CheckHour.objects.create(
                monitor=create_monitor(name="another"),
                hour=START,
                checks=1,
                failures=0,
                latency_buckets={},
            )
            estimates.fill()
            assert stored(monitor) == want


@hypothesis_settings(deadline=None, max_examples=60)
@given(seed=st.integers(0, 2**32))
def test_any_history_gives_the_same_hours_after_a_rollback_to_v0_2_0(seed):
    """v0.2.0 sums up a random stretch in the middle, without the time, and writes no
    row for an hour without a check."""
    r = random.Random(seed)
    now, periods, checks = a_history(r)
    monitor = with_history(periods, checks)
    back, again = sorted(r.randint(0, now // HOUR_MS) for _ in range(2))

    retention.roll_up(moment(back * HOUR_MS) + retention.SETTLE)
    folding.fold()
    retention.roll_up(moment(again * HOUR_MS) + retention.SETTLE)
    its_own = CheckHour.objects.filter(hour__gte=moment(back * HOUR_MS))
    its_own.filter(checks=0, invalid_checks=0).delete()
    its_own.update(judged_ms=None, down_ms=None, degraded_ms=None, maintenance_ms=None)
    folding.fold()  # a run of this release that sums up nothing first
    retention.roll_up(moment(now) + retention.SETTLE)
    estimates.fill()
    folding.fold()

    assert stored(monitor) == expected(now, periods, checks)
    assert not CheckHour.objects.filter(time_estimated=True).exists()


def with_history(periods: list[Period], checks: list[Seen]) -> Monitor:
    # One database transaction holds every example.
    Monitor.all_objects.all().delete()
    MonitorIntervalPeriod.objects.all().delete()
    monitor = alive(periods[0][0], moment(periods[0][1]))
    MonitorIntervalPeriod.objects.all().delete()
    MonitorIntervalPeriod.objects.bulk_create(
        MonitorIntervalPeriod(
            monitor_id=monitor.pk,
            interval_s=interval,
            since=moment(since),
            until=None if until is None else moment(until),
            counts_from=moment(since),
        )
        for interval, since, until in periods
    )
    counted_again()
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=moment(began),
            outcome=outcome,
            latency_ms=100,
            during_maintenance=in_maintenance,
        )
        for began, outcome, in_maintenance in checks
    )
    return monitor
