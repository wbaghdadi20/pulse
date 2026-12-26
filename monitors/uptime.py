"""Uptime and latency, computed by Postgres. Used by the uptime endpoint and the status page."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from typing import Any, Self

from django.conf import settings
from django.db import connection
from django.db.models import Aggregate, Count, Q, QuerySet, Sum
from django.db.models.expressions import RawSQL
from django.utils import timezone

from core.db import PercentileDisc

from . import latency, retention, state
from .models import Check, CheckHour, CheckOutcome, Monitor

P95 = 0.95
DOWN = Q(outcome=CheckOutcome.DOWN)
IN_MAINTENANCE = Q(during_maintenance=True)
COUNT_OF = "count_of"


@dataclass(frozen=True)
class Totals:
    """What a monitor's checks over some stretch of time add up to. At least one
    check. `failures` are the down ones; the maintenance counts are among them.

    A field with COUNT_OF in its metadata is a count of the checks its Q matches (None:
    all of them), summed from the CheckHour column of the same name."""

    checks: int = field(metadata={COUNT_OF: None})
    failures: int = field(metadata={COUNT_OF: DOWN})
    maintenance_checks: int = field(metadata={COUNT_OF: IN_MAINTENANCE})
    maintenance_failures: int = field(metadata={COUNT_OF: IN_MAINTENANCE & DOWN})
    p95_latency_ms: float


COUNTED_FIELDS: dict[str, Q | None] = {
    each.name: each.metadata[COUNT_OF]
    for each in fields(Totals)
    if COUNT_OF in each.metadata
}


def aggregates() -> dict[str, Aggregate]:
    """Over raw checks. Only outcome, during_maintenance and latency_ms are read: the
    index the query runs on carries them, so Postgres never visits the table
    (count(*), not count(id); a filtered count names a column, never null)."""
    return {**_raw_counts(), "p95": PercentileDisc("latency_ms", P95)}


@dataclass(frozen=True)
class Window:
    """The last `days` days, read from where their checks are. Without `rolled`:
    every raw check after `start`, exact. With it: the hourly sums from `start`, the
    top of the window's first hour, until `rolled`, and the raw checks from `rolled`
    on, the ones not summed up yet. `of` picks the monitors: it filters checks and
    check hours alike, e.g. Q(monitor=monitor)."""

    start: datetime
    rolled: datetime | None = None

    @classmethod
    def last(cls, days: int, now: datetime) -> Window:
        since = now - timedelta(days=days)
        rolled = None
        if days > settings.PULSE_RAW_CHECK_DAYS:
            rolled = retention.rolled_up_until()
        if rolled is None or rolled <= since:
            return cls(since)
        return cls(retention.start_of_hour(since), rolled)

    def checks(self, of: Q) -> QuerySet[Check]:
        """The judged checks: an invalid one judged nothing (docs/adr/0057)."""
        return self.every_check(of).exclude(outcome=CheckOutcome.INVALID)

    def every_check(self, of: Q) -> QuerySet[Check]:
        if self.rolled is None:
            return Check.objects.filter(of, checked_at__gt=self.start)
        return Check.objects.filter(of, checked_at__gte=self.rolled)

    def hours(self, of: Q) -> QuerySet[CheckHour]:
        if self.rolled is None:
            return CheckHour.objects.none()
        return CheckHour.objects.filter(of, hour__gte=self.start, hour__lt=self.rolled)


@dataclass(frozen=True)
class Coverage:
    """A monitor's whole UTC clock hours over some stretch of time (ADR 0047). Of
    the hours that count, `covered` had a result recent enough that the monitor was
    not unknown; `maintenance` hours, whose checks all ran in a window, are left out
    of both. The creation hour and the current one count only once covered."""

    counted: int
    maintenance: int
    covered: int

    def __add__(self, other: Self) -> Self:
        return type(self)(
            self.counted + other.counted,
            self.maintenance + other.maintenance,
            self.covered + other.covered,
        )


NO_COVERAGE = Coverage(0, 0, 0)

# The hours of some monitors, judged by ADR 0047's rule: the CTEs `picked`,
# `rolled`, `results`, `hours_with_results` and `judged`, one row of `judged` per
# monitor and clock hour. An hour has a result when check_hours holds one for it
# (hours before the roll-up's end) or a raw check falls in it (from there on); an
# invalid check is no result, so an hour row counts only with a judged check. An
# hour is covered when it or one of the hours before it within the freshness limit
# has a result: for an interval up to 20 minutes, the hour itself. The running max
# finds the newest hour with a result at or before each one; the series starts that
# many hours before the first hour that counts and ends at `last_hour`, or at the
# deletion's hour. The creation hour, the deletion hour and the current one are
# provisional: they count only once covered. Each monitor's checks are read in a
# LATERAL, one range of (monitor_id, checked_at) each; OFFSET 0 stops Postgres from
# pulling it up into a join that scans the whole table. The ORM builds the
# monitors' query (id, created_at, deleted_at, limit_s) and the newest summed
# hour's (retention.newest_hour); judged_hours() gives its parameters.
JUDGED_HOURS = """
    picked AS (
        SELECT monitors.id,
               ceil(monitors.limit_s / 3600.0)::int - 1 AS lookback,
               date_trunc(
                   'hour', greatest(monitors.created_at, %s::timestamptz), 'UTC'
               ) AS first_hour,
               date_trunc('hour', monitors.created_at, 'UTC') AS created_hour,
               date_trunc('hour', monitors.deleted_at, 'UTC') AS deleted_hour,
               least(
                   %s::timestamptz, date_trunc('hour', monitors.deleted_at, 'UTC')
               ) AS last_hour
        FROM ({monitors}) AS monitors
    ),
    rolled AS (
        SELECT ({newest_hour}) + interval '1 hour' AS until
    ),
    results AS (
        SELECT picked.id AS monitor_id, hours.hour, hours.outside_maintenance
        FROM picked
        CROSS JOIN LATERAL (
            SELECT check_hours.hour,
                   check_hours.checks > check_hours.maintenance_checks
                       AS outside_maintenance
            FROM check_hours
            WHERE check_hours.monitor_id = picked.id
              AND check_hours.checks > 0
              AND check_hours.hour
                  >= picked.first_hour - picked.lookback * interval '1 hour'
              AND check_hours.hour < (SELECT until FROM rolled)
        ) AS hours
        UNION ALL
        SELECT picked.id, date_trunc('hour', recent.checked_at, 'UTC'),
               NOT recent.during_maintenance
        FROM picked
        CROSS JOIN LATERAL (
            SELECT checks.checked_at, checks.during_maintenance
            FROM checks
            WHERE checks.monitor_id = picked.id
              AND checks.outcome <> 'invalid'
              AND checks.checked_at >= greatest(
                  picked.first_hour - picked.lookback * interval '1 hour',
                  (SELECT until FROM rolled)
              )
              AND checks.checked_at < picked.last_hour + interval '1 hour'
            OFFSET 0
        ) AS recent
    ),
    hours_with_results AS (
        SELECT monitor_id, hour, bool_or(outside_maintenance) AS outside_maintenance
        FROM results
        GROUP BY 1, 2
    ),
    judged AS (
        SELECT picked.id AS monitor_id,
               slot.hour,
               slot.hour >= picked.first_hour AS in_window,
               slot.hour IN (picked.created_hour, %s::timestamptz)
                   OR slot.hour IS NOT DISTINCT FROM picked.deleted_hour
                   AS provisional,
               with_results.outside_maintenance,
               coalesce(
                   max(with_results.hour) OVER (
                       PARTITION BY picked.id ORDER BY slot.hour
                   ) >= slot.hour - picked.lookback * interval '1 hour',
                   false
               ) AS covered
        FROM picked
        CROSS JOIN LATERAL generate_series(
            picked.first_hour - picked.lookback * interval '1 hour',
            picked.last_hour,
            interval '1 hour'
        ) AS slot (hour)
        LEFT JOIN hours_with_results AS with_results
          ON with_results.monitor_id = picked.id AND with_results.hour = slot.hour
    )
"""

# Over rows of `judged`: the hours counted, in maintenance, and covered (Coverage).
JUDGED_COUNTS = """
    count(*) FILTER (
        WHERE outside_maintenance IS DISTINCT FROM false
          AND (covered OR NOT provisional)
    )::int,
    count(*) FILTER (WHERE outside_maintenance = false)::int,
    count(*) FILTER (WHERE outside_maintenance IS DISTINCT FROM false AND covered)::int
"""

COVERAGE = (
    """
    WITH {judged}
    SELECT monitor_id, (hour AT TIME ZONE 'UTC')::date,"""
    + JUDGED_COUNTS
    + """
    FROM judged
    WHERE in_window
    GROUP BY 1, 2
"""
)


def judged_hours(
    monitors: QuerySet[Monitor], since: datetime, last_hour: datetime, now: datetime
) -> tuple[str, list[Any]]:
    """JUDGED_HOURS for these monitors, from the hour `since` falls in to
    `last_hour` included, the hour of `now` provisional, and its parameters."""
    monitors_sql, monitors_params = (
        monitors.values("id", "created_at", "deleted_at")
        .annotate(limit_s=state.freshness_limit_s())
        .query.sql_with_params()
    )
    newest_hour, newest_params = retention.newest_hour().query.sql_with_params()
    return (
        JUDGED_HOURS.format(monitors=monitors_sql, newest_hour=newest_hour),
        [
            since,
            last_hour,
            *monitors_params,
            *newest_params,
            retention.start_of_hour(now),
        ],
    )


def coverage(of: Q, since: datetime, now: datetime) -> dict[int, dict[date, Coverage]]:
    """Per monitor id (`of` picks live monitors, e.g. Q(pk=...)) and UTC day, from
    the hour `since` falls in to the current one: the hours of Window.last(days, now)
    whether it reads raw checks or hours. Callers add the days up for the whole
    window."""
    judged, params = judged_hours(
        Monitor.objects.filter(of), since, retention.start_of_hour(now), now
    )
    found: defaultdict[int, dict[date, Coverage]] = defaultdict(dict)
    with connection.cursor() as cursor:
        cursor.execute(COVERAGE.format(judged=judged), params)
        for monitor_id, day, counted, maintenance, covered in cursor.fetchall():
            found[monitor_id][day] = Coverage(counted, maintenance, covered)
    return dict(found)


def in_all(days: Mapping[date, Coverage]) -> Coverage:
    return sum(days.values(), NO_COVERAGE)


def totals(of: Q, days: int, now: datetime | None = None) -> dict[int, Totals]:
    """Per monitor id, over the last `days` days (Window). From hourly sums, the p95
    comes from latency buckets and is within 5% of the real one."""
    window = Window.last(days, now or timezone.now())
    if window.rolled is None:
        return _exact(window.checks(of))
    return _summed(window.hours(of), window.checks(of))


def summarise(totals: Totals | None, coverage: Coverage) -> dict[str, Any]:
    """Rounded for display. No checks: nulls, not zeros. Uptime leaves out the checks
    run during maintenance, whose share is given next to it: null when every check
    was. Hours without checks are not in uptime: coverage says how many there were."""
    covered = {
        "coverage_percent": percent_covered(coverage),
        "hours_without_checks": coverage.counted - coverage.covered,
    }
    if totals is None:
        return {
            "uptime_percent": None,
            "maintenance_percent": None,
            "p95_latency_ms": None,
            "checks": 0,
            **covered,
        }
    judged = totals.checks - totals.maintenance_checks
    up = judged - (totals.failures - totals.maintenance_failures)
    return {
        "uptime_percent": round(up / judged * 100, 2) if judged else None,
        "maintenance_percent": round(
            totals.maintenance_checks / totals.checks * 100, 2
        ),
        "p95_latency_ms": round(totals.p95_latency_ms),
        "checks": totals.checks,
        **covered,
    }


def percent_covered(coverage: Coverage) -> float | None:
    if not coverage.counted:
        return None
    return round(coverage.covered / coverage.counted * 100, 2)


def _raw_counts() -> dict[str, Aggregate]:
    return {
        _read_as(name): Count("*") if which is None else Count("outcome", filter=which)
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
        buckets[row["monitor_id"]][row["bucket"]] += row_counts["checks"]

    return {
        monitor_id: Totals(
            **total, p95_latency_ms=latency.percentile(buckets[monitor_id], P95)
        )
        for monitor_id, total in counts.items()
        if total["checks"]  # hours of invalid checks only: none judged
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
