"""Uptime and latency, computed by Postgres. Used by the uptime endpoint and the status page."""

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal, Self

from django.conf import settings
from django.db import connection
from django.db.models import Aggregate, Count, Q, QuerySet, Sum
from django.db.models.expressions import RawSQL
from django.utils import timezone

from core.db import PercentileDisc

from . import estimates, latency, retention, timeline
from .models import Check, CheckHour, CheckOutcome, Monitor

P95 = 0.95
INVALID = Q(outcome=CheckOutcome.INVALID)
COUNT_OF = "count_of"


@dataclass(frozen=True)
class Totals:
    """What a monitor's checks over some stretch of time add up to: counts, and the
    p95 of the judged ones (none: null). An invalid check judged nothing
    (docs/adr/0057): it is in no other count.

    A field with COUNT_OF in its metadata is a count of the checks its Q matches,
    summed from the CheckHour column of the same name."""

    checks: int = field(metadata={COUNT_OF: ~INVALID})
    invalid_checks: int = field(metadata={COUNT_OF: INVALID})
    p95_latency_ms: float | None


COUNTED_FIELDS: dict[str, Q] = {
    each.name: each.metadata[COUNT_OF]
    for each in fields(Totals)
    if COUNT_OF in each.metadata
}


def aggregates() -> dict[str, Aggregate]:
    """Over raw checks. Only outcome and latency_ms are read: the index the query runs
    on carries them, so Postgres never visits the table (a filtered count names a
    column, never null)."""
    return {**_raw_counts(), "p95": PercentileDisc("latency_ms", P95, filter=~INVALID)}


def start_of_window(days: int, now: datetime) -> datetime:
    return retention.start_of_hour(now - timedelta(days=days))


@dataclass(frozen=True)
class Window:
    """The last `days` days and the rest of the hour they begin in, whose top is
    `start`: time is stored by the hour, and the counts must cover what it covers.
    Without `rolled`, every raw check from `start` on. With it: the hourly sums until
    `rolled`, and the raw checks from `rolled` on, the ones not summed up yet. `of`
    picks the monitors: it filters checks and check hours alike, e.g.
    Q(monitor=monitor)."""

    start: datetime
    rolled: datetime | None = None

    @classmethod
    def last(cls, days: int, now: datetime) -> Window:
        start = start_of_window(days, now)
        rolled = None
        if days > settings.PULSE_RAW_CHECK_DAYS:
            rolled = retention.rolled_up_until()
        if rolled is None or rolled <= start:
            return cls(start)
        return cls(start, rolled)

    def checks(self, of: Q) -> QuerySet[Check]:
        """The judged checks: an invalid one judged nothing (docs/adr/0057)."""
        return self.every_check(of).exclude(outcome=CheckOutcome.INVALID)

    def every_check(self, of: Q) -> QuerySet[Check]:
        return Check.objects.filter(of, checked_at__gte=self.rolled or self.start)

    def hours(self, of: Q) -> QuerySet[CheckHour]:
        if self.rolled is None:
            return CheckHour.objects.none()
        return CheckHour.objects.filter(of, hour__gte=self.start, hour__lt=self.rolled)


@dataclass(frozen=True)
class Time:
    """What a stretch of a monitor's time was (docs/adr/0065, part 2), in whole
    milliseconds. `eligible_ms` is the time it was monitored, outside maintenance; a
    check that judged stands for `judged_ms` of it, `degraded_ms` and `down_ms` of
    those by what it found. Nobody knows the rest."""

    eligible_ms: int = 0
    maintenance_ms: int = 0
    judged_ms: int = 0
    degraded_ms: int = 0
    down_ms: int = 0
    checks_due: int = 0

    def __add__(self, other: Self) -> Self:
        return type(self)(
            *(getattr(self, name) + getattr(other, name) for name in TIME_FIELDS)
        )

    @property
    def unobserved_ms(self) -> int:
        # Never below zero: the share of an hour not measured yet (OBSERVED) can be
        # more than the hour was monitored for.
        return max(0, self.eligible_ms - self.judged_ms)

    @property
    def availability(self) -> Fraction | None:
        """Of the judged time, the share not down."""
        return _share(self.judged_ms - self.down_ms, self.judged_ms)

    @property
    def slow(self) -> Fraction | None:
        """Of the time up, the share degraded."""
        return _share(self.degraded_ms, self.judged_ms - self.down_ms)

    @property
    def coverage(self) -> Fraction | None:
        """Of the eligible time, the share judged."""
        return _share(self.eligible_ms - self.unobserved_ms, self.eligible_ms)

    @property
    def maintenance(self) -> Fraction | None:
        """Of the time monitored, the share in maintenance."""
        return _share(self.maintenance_ms, self.eligible_ms + self.maintenance_ms)

    def completion(self, checks_made: int) -> Fraction | None:
        """Of the checks due, the share made: a check more than were due adds none."""
        return _share(min(checks_made, self.checks_due), self.checks_due)


TIME_FIELDS = [each.name for each in fields(Time)]
NO_TIME = Time()


def _share(part: int, whole: int) -> Fraction | None:
    return Fraction(part, whole) if whole else None


def percent(share: Fraction | None) -> float | None:
    """Floored to two decimals: 100 only when it is the whole."""
    return None if share is None else math.floor(share * 10000) / 100


def minutes_down_to(ms: int | Fraction) -> float:
    return math.floor(Fraction(ms) / 600) / 100


def minutes_up_to(ms: int | Fraction) -> float:
    return math.ceil(Fraction(ms) / 600) / 100


# The time of the monitors the ORM's query picks (id, created_at), from
# `start`, the top of an hour, to `until`: CTEs up to `time`, one row per monitor and
# hour or day (`starts`). The hours before the roll-up's end come from check_hours, the
# rest from raw checks, in one statement so that a roll-up's commit in between moves
# nothing. Rows are added up, never joined: a join on the monitor alone would compare
# each hour with each other one. An hour or day nobody monitored has no row, whatever
# check_hours has of it: what the time of a day is joined to counts only while the
# monitor was monitored.
TIME = f"""
    picked AS ({{monitors}}),
    cut AS (
        SELECT greatest(
                   %(start)s::timestamptz, ({{newest_hour}}) + interval '1 hour'
               ) AS raw_from,
               %(start)s::timestamptz
                   - interval '{timeline.LONGEST_SLOT.total_seconds():.0f} seconds'
                   AS periods_from
    ),
    {timeline.ALIVE},
    {timeline.MEASURED},
    {{monitored}},
    {{estimates}}
    observed AS (
        SELECT hours.*
        FROM picked
        CROSS JOIN LATERAL (
            SELECT monitor_id, hour, maintenance_ms, judged_ms, degraded_ms, down_ms,
                   time_estimated
            FROM check_hours
            WHERE check_hours.monitor_id = picked.id
              AND check_hours.hour >= %(start)s::timestamptz
              AND check_hours.hour < least(
                  (SELECT raw_from FROM cut), %(until)s::timestamptz
              )
              AND check_hours.judged_ms IS NOT NULL
            OFFSET 0
        ) AS hours
        UNION ALL
        SELECT monitor_id, hour, maintenance_ms, judged_ms, degraded_ms, down_ms, false
        FROM measured
        {{estimated}}
    ),
    time AS (
        SELECT monitor_id, starts,
               (sum(monitored_ms) - sum(maintenance_ms))::bigint AS eligible_ms,
               sum(maintenance_ms)::bigint AS maintenance_ms,
               sum(judged_ms)::bigint AS judged_ms,
               sum(degraded_ms)::bigint AS degraded_ms,
               sum(down_ms)::bigint AS down_ms,
               sum(checks_due)::int AS checks_due,
               bool_or(time_estimated) AS time_estimated
        FROM (
            SELECT monitor_id, starts, monitored_ms, checks_due, 0 AS maintenance_ms,
                   0 AS judged_ms, 0 AS degraded_ms, 0 AS down_ms,
                   false AS time_estimated, true AS was_monitored
            FROM monitored
            UNION ALL
            SELECT monitor_id, date_trunc('{{unit}}', hour, 'UTC'), 0, 0,
                   maintenance_ms, judged_ms, degraded_ms, down_ms, time_estimated,
                   false
            FROM observed
        ) AS parts
        GROUP BY 1, 2
        HAVING bool_or(was_monitored)
    )"""


# While an hour v0.2.0 summed up waits for the hourly job, a read estimates it as the job
# will (estimates.HOURS), from rows a day further each way for the checks that cover the
# window's hours. Any monitor's: a slow one's hours can wait without a row to say so.
ESTIMATES = f"""
    {estimates.FIRST_READ},
    rows AS MATERIALIZED (
        SELECT hours.*
        FROM picked
        CROSS JOIN LATERAL (
            SELECT monitor_id, hour, checks, failures, degraded, maintenance_checks,
                   maintenance_failures, maintenance_degraded, invalid_checks, judged_ms
            FROM check_hours
            WHERE check_hours.monitor_id = picked.id
              AND check_hours.hour >= (SELECT hour FROM first_read)
              AND check_hours.hour < least(
                  (SELECT raw_from FROM cut), %(until)s::timestamptz + interval '1 day'
              )
            OFFSET 0
        ) AS hours
    ),
    {estimates.HOURS},
    still_waiting AS (
        SELECT *
        FROM (
            SELECT *, bool_or(has_time) OVER (PARTITION BY monitor_id, hour) AS taken
            FROM (
                SELECT monitor_id, hour, maintenance_ms, judged_ms, degraded_ms,
                       down_ms, false AS has_time
                FROM estimated
                UNION ALL
                SELECT monitor_id, hour, 0, 0, 0, 0, true
                FROM rows
                WHERE judged_ms IS NOT NULL
            ) AS each
        ) AS each
        WHERE NOT taken AND hour < (SELECT raw_from FROM cut)
          AND hour >= %(start)s::timestamptz AND hour < %(until)s::timestamptz
    ),"""
ESTIMATED = """
        UNION ALL
        SELECT monitor_id, hour, maintenance_ms, judged_ms, degraded_ms, down_ms, true
        FROM still_waiting"""


def picked(monitors: QuerySet[Monitor]) -> tuple[str, dict[str, Any]]:
    """The body of a CTE `picked` (id, created_at) of these monitors, and its
    parameters."""
    sql, values = monitors.values("id", "created_at").query.sql_with_params()
    named = {f"picked_{n}": value for n, value in enumerate(values)}
    return sql % tuple(f"%({name})s" for name in named), named


def time_statement(
    monitors: QuerySet[Monitor],
    start: datetime,
    until: datetime,
    unit: Literal["hour", "day"],
) -> tuple[str, dict[str, Any]]:
    """TIME for these monitors, and its parameters."""
    picked_sql, picked_params = picked(monitors)
    newest_hour, none = retention.newest_hour().query.sql_with_params()
    assert not none
    waiting = estimates.first_missing()
    return (
        TIME.format(
            monitors=picked_sql,
            newest_hour=newest_hour,
            monitored=timeline.monitored(unit),
            unit=unit,
            estimates=ESTIMATES if waiting else "",
            estimated=ESTIMATED if waiting else "",
        ),
        {**picked_params, "start": start, "until": until, "waiting": waiting},
    )


def time_per_day(of: Q, days: int, now: datetime) -> dict[int, dict[date, Time]]:
    """Per monitor id (`of` picks live monitors, e.g. Q(pk=...)) and UTC day, over
    Window.last(days, now)."""
    start = start_of_window(days, now)
    ctes, params = time_statement(Monitor.objects.filter(of), start, now, "day")
    found: defaultdict[int, dict[date, Time]] = defaultdict(dict)
    with connection.cursor() as cursor:
        cursor.execute(
            f"WITH {ctes} SELECT monitor_id, (starts AT TIME ZONE 'UTC')::date,"
            f" {', '.join(TIME_FIELDS)} FROM time",
            params,
        )
        for monitor_id, day, *figures in cursor.fetchall():
            found[monitor_id][day] = Time(*figures)
    return dict(found)


def time_in_all(of: Q, days: int, now: datetime) -> dict[int, Time]:
    """time_per_day(), each monitor's days added up by Postgres: one row for each,
    where many monitors' days would not fit in a process."""
    return time_between(Monitor.objects.filter(of), start_of_window(days, now), now)


def time_between(
    monitors: QuerySet[Monitor], start: datetime, until: datetime
) -> dict[int, Time]:
    """From `start`, the top of an hour, to `until`."""
    ctes, params = time_statement(monitors, start, until, "day")
    sums = ", ".join(f"sum({name})::bigint" for name in TIME_FIELDS)
    with connection.cursor() as cursor:
        cursor.execute(
            f"WITH {ctes} SELECT monitor_id, {sums} FROM time GROUP BY 1", params
        )
        return {monitor_id: Time(*figures) for monitor_id, *figures in cursor}


def in_all(days: Mapping[date, Time] | None) -> Time:
    return sum((days or {}).values(), NO_TIME)


def totals(of: Q, days: int, now: datetime | None = None) -> dict[int, Totals]:
    """Per monitor id, over the last `days` days (Window). From hourly sums, the p95
    comes from latency buckets and is within 5% of the real one."""
    window = Window.last(days, now or timezone.now())
    if window.rolled is None:
        return _exact(window.every_check(of))
    return _summed(window.hours(of), window.every_check(of))


def shares(time: Time) -> dict[str, Any]:
    """Rounded for display. Null, never zero, where there is nothing to take a share
    of."""
    return {
        "uptime_percent": rounded(time.availability),
        "maintenance_percent": rounded(time.maintenance),
        "coverage_percent": percent(time.coverage),
        "unobserved_minutes": minutes_up_to(time.unobserved_ms),
    }


def summarise(totals: Totals | None, time: Time) -> dict[str, Any]:
    """shares(), with the counts and the p95 of the checks."""
    p95 = None if totals is None else totals.p95_latency_ms
    made = totals.checks + totals.invalid_checks if totals else 0
    return {
        **shares(time),
        "p95_latency_ms": None if p95 is None else round(p95),
        "checks": totals.checks if totals else 0,
        "checks_due": time.checks_due,
        "completion_percent": percent(time.completion(made)),
    }


def rounded(share: Fraction | None) -> float | None:
    return None if share is None else round(float(share * 100), 2)


def _raw_counts() -> dict[str, Aggregate]:
    return {
        _read_as(name): Count("outcome", filter=which)
        for name, which in COUNTED_FIELDS.items()
    }


def _hour_sums() -> dict[str, Aggregate]:
    return {_read_as(name): Sum(name) for name in COUNTED_FIELDS}


def _read_as(name: str) -> str:
    # Django refuses an annotation named like a model field, and CheckHour has these.
    return f"n_{name}"


def _counts_in(row: Mapping[str, Any]) -> dict[str, int]:
    return {name: row[_read_as(name)] for name in COUNTED_FIELDS}


def _exact(checks: QuerySet[Check]) -> dict[int, Totals]:
    rows: Iterable[Mapping[str, Any]] = checks.values("monitor_id").annotate(
        **aggregates()
    )
    return {
        row["monitor_id"]: Totals(**_counts_in(row), p95_latency_ms=row["p95"])
        for row in rows
    }


def _summed(hours: QuerySet[CheckHour], recent: QuerySet[Check]) -> dict[int, Totals]:
    """Hours already summed up and the checks since, added together: three queries."""
    counts: defaultdict[int, Counter[str]] = defaultdict(Counter)
    buckets: defaultdict[int, Counter[int]] = defaultdict(Counter)

    for row in hours.values("monitor_id").annotate(**_hour_sums()):
        counts[row["monitor_id"]].update(_counts_in(row))
    for monitor_id, bucket, count in _bucket_sums(hours):
        buckets[monitor_id][bucket] += count
    for row in (
        recent.annotate(bucket=RawSQL(latency.BUCKET_SQL, []))
        .values("monitor_id", "bucket")
        .annotate(**_raw_counts())
    ):
        row_counts = _counts_in(row)
        counts[row["monitor_id"]].update(row_counts)
        if row_counts["checks"]:
            buckets[row["monitor_id"]][row["bucket"]] += row_counts["checks"]

    return {
        monitor_id: Totals(
            **total,
            p95_latency_ms=latency.percentile(buckets[monitor_id], P95)
            if buckets[monitor_id]
            else None,
        )
        for monitor_id, total in counts.items()
    }


def _bucket_sums(hours: QuerySet[CheckHour]) -> list[tuple[int, int, int]]:
    """(monitor id, bucket, checks) with each hour's latency_buckets added up.

    Postgres unpacks the JSON and adds it up, so one row per monitor and bucket
    comes back instead of every hour. The ORM builds the inner query (which hours);
    it has no way to say jsonb_each_text.
    """
    inner, params = hours.values(
        "monitor_id", "latency_buckets"
    ).query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT hours.monitor_id, entry.key::int, sum(entry.value::int)::int "
            f"FROM ({inner}) AS hours, jsonb_each_text(hours.latency_buckets) AS entry "
            "GROUP BY 1, 2",
            params,
        )
        return list(cursor.fetchall())
