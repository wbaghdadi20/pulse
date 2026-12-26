"""Each monitor's UTC days, summed up by one statement: what the reliability report
reads, live for the days not rolled up yet, and what the daily roll-up stores in
check_days, never to change again (docs/adr/0055)."""

import json
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Self

from django.conf import settings
from django.db import connection
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone

from core.db import delete_at_once

from . import estimates, retention, target_history, uptime
from .latency import BUCKET_SQL
from .models import (
    CheckDay,
    CheckOutcome,
    FoldedHour,
    IncidentSummary,
    Monitor,
    MonitorIntervalPeriod,
    MonitorTeamPeriod,
    PurgedMonitor,
)

DAY = timedelta(days=1)
# The first run after an upgrade rolls up to 400 days, in 13 hourly runs; reports
# compute the days not rolled up yet meanwhile.
DAYS_PER_RUN = 31
UP = CheckOutcome.UP.value
DEGRADED = CheckOutcome.DEGRADED.value
DOWN = CheckOutcome.DOWN.value
# The outcomes that are a result. A check with any other (`invalid`, docs/adr/0057)
# is counted apart, in invalid_checks, and nowhere else, as check_hours does.
JUDGED = f"('{UP}', '{DEGRADED}', '{DOWN}')"


@dataclass(frozen=True)
class DayFigures:
    """One monitor's day in one team (team_id None: at organization level), as
    CheckDay stores it."""

    monitor_id: int
    day: date
    team_id: int | None
    checks: int
    failures: int
    degraded: int
    maintenance_checks: int
    maintenance_failures: int
    maintenance_degraded: int
    invalid_checks: int
    eligible_ms: int
    maintenance_ms: int
    judged_ms: int
    degraded_ms: int
    down_ms: int
    checks_due: int
    time_estimated: bool
    coverage_line: int
    latency_buckets: dict[str, int]
    passing_latency_buckets: dict[str, int]
    status_counts: dict[str, int]
    error_counts: dict[str, int]

    @property
    def time(self) -> uptime.Time:
        return uptime.Time(**{n: getattr(self, n) for n in uptime.TIME_FIELDS})

    @classmethod
    def of_row(cls, row: Sequence[Any]) -> Self:
        """From a row of DAILY: Django leaves jsonb as text in a raw query."""
        *counts, latency, passing, codes, causes = row
        return cls(
            *counts, *(json.loads(each) for each in (latency, passing, codes, causes))
        )


COLUMNS = ", ".join(each.name for each in fields(DayFigures))

# After uptime.TIME, by the hour. Each hour goes to the team of the monitor's newest
# period started at or before it; an hour before the first period (the creation's) to
# the first one. Counts come from check_hours before the roll-up's end and from raw
# checks after, as the time does, joined to the hours they fall in: none outside the
# monitor's life. An hour's four jsonb counts are unpacked and added up per key.
# team_key is the team id or 0, so that joins and groups never meet a null.
DAILY = f"""
    WITH {{time}},
    slots AS (
        SELECT time.*, time.starts AS hour,
               (time.starts AT TIME ZONE 'UTC')::date AS day,
               coalesce(
                   (SELECT coalesce(team_id, 0) FROM monitor_team_periods
                    WHERE monitor_id = time.monitor_id AND since <= time.starts
                    ORDER BY since DESC, id DESC LIMIT 1),
                   (SELECT coalesce(team_id, 0) FROM monitor_team_periods
                    WHERE monitor_id = time.monitor_id
                    ORDER BY since, id LIMIT 1),
                   0
               ) AS team_key
        FROM time
    ),
    summed AS (
        SELECT hours.*
        FROM picked
        CROSS JOIN LATERAL (
            SELECT * FROM check_hours
            WHERE check_hours.monitor_id = picked.id
              AND check_hours.hour >= %(start)s::timestamptz
              AND check_hours.hour < least(
                  (SELECT raw_from FROM cut), %(until)s::timestamptz
              )
            OFFSET 0
        ) AS hours
    ),
    raw AS MATERIALIZED (
        SELECT picked.id AS monitor_id,
               date_trunc('hour', recent.checked_at, 'UTC') AS hour,
               recent.outcome, recent.during_maintenance, recent.status_code,
               recent.error_type, {BUCKET_SQL} AS bucket
        FROM picked
        CROSS JOIN LATERAL (
            SELECT checks.checked_at, checks.outcome, checks.during_maintenance,
                   checks.status_code, checks.error_type, checks.latency_ms
            FROM checks
            WHERE checks.monitor_id = picked.id
              AND checks.checked_at >= (SELECT raw_from FROM cut)
              AND checks.checked_at < %(until)s::timestamptz
            OFFSET 0
        ) AS recent
    ),
    counts AS (
        SELECT monitor_id, hour, checks, failures, degraded, maintenance_checks,
               maintenance_failures, maintenance_degraded, invalid_checks
        FROM summed
        UNION ALL
        SELECT monitor_id, hour,
               count(*) FILTER (WHERE outcome IN {JUDGED}),
               count(*) FILTER (WHERE outcome = '{DOWN}'),
               count(*) FILTER (WHERE outcome = '{DEGRADED}'),
               count(*) FILTER (WHERE during_maintenance AND outcome IN {JUDGED}),
               count(*) FILTER (WHERE during_maintenance AND outcome = '{DOWN}'),
               count(*) FILTER (
                   WHERE during_maintenance AND outcome = '{DEGRADED}'
               ),
               count(*) FILTER (WHERE outcome NOT IN {JUDGED})
        FROM raw
        GROUP BY 1, 2
    ),
    entries AS (
        SELECT summed.monitor_id, summed.hour, kinds.kind, entry.key,
               entry.value::int AS n
        FROM summed
        CROSS JOIN LATERAL (VALUES
            ('latency', summed.latency_buckets),
            ('passing', summed.passing_latency_buckets),
            ('code', summed.status_counts),
            ('cause', summed.error_counts)
        ) AS kinds (kind, counts)
        CROSS JOIN LATERAL jsonb_each_text(kinds.counts) AS entry
        UNION ALL
        SELECT raw.monitor_id, raw.hour, kinds.kind, kinds.key, count(*)
        FROM raw
        CROSS JOIN LATERAL (VALUES
            ('latency', raw.bucket::text),
            ('passing', CASE WHEN raw.outcome IN ('{UP}', '{DEGRADED}')
                             THEN raw.bucket::text END),
            ('code', raw.status_code::text),
            ('cause', raw.error_type::text)
        ) AS kinds (kind, key)
        WHERE kinds.key IS NOT NULL AND raw.outcome IN {JUDGED}
        GROUP BY 1, 2, 3, 4
    ),
    time_per_day AS (
        SELECT monitor_id, day, team_key,
               sum(eligible_ms)::int AS eligible_ms,
               sum(maintenance_ms)::int AS maintenance_ms,
               sum(judged_ms)::int AS judged_ms,
               sum(degraded_ms)::int AS degraded_ms,
               sum(down_ms)::int AS down_ms,
               sum(checks_due)::int AS checks_due,
               bool_or(time_estimated) AS time_estimated
        FROM slots
        GROUP BY 1, 2, 3
    ),
    counts_per_day AS (
        SELECT slots.monitor_id, slots.day, slots.team_key,
               sum(counts.checks)::int AS checks,
               sum(counts.failures)::int AS failures,
               sum(counts.degraded)::int AS degraded,
               sum(counts.maintenance_checks)::int AS maintenance_checks,
               sum(counts.maintenance_failures)::int AS maintenance_failures,
               sum(counts.maintenance_degraded)::int AS maintenance_degraded,
               sum(counts.invalid_checks)::int AS invalid_checks
        FROM slots
        JOIN counts USING (monitor_id, hour)
        GROUP BY 1, 2, 3
    ),
    maps_per_day AS (
        SELECT monitor_id, day, team_key,
               jsonb_object_agg(key, n) FILTER (WHERE kind = 'latency') AS latency,
               jsonb_object_agg(key, n) FILTER (WHERE kind = 'passing') AS passing,
               jsonb_object_agg(key, n) FILTER (WHERE kind = 'code') AS codes,
               jsonb_object_agg(key, n) FILTER (WHERE kind = 'cause') AS causes
        FROM (
            SELECT slots.monitor_id, slots.day, slots.team_key, entries.kind,
                   entries.key, sum(entries.n)::int AS n
            FROM slots
            JOIN entries USING (monitor_id, hour)
            GROUP BY 1, 2, 3, 4, 5
        ) AS per_key
        GROUP BY 1, 2, 3
    )
    SELECT times.monitor_id, times.day, nullif(times.team_key, 0),
           coalesce(sums.checks, 0), coalesce(sums.failures, 0),
           coalesce(sums.degraded, 0), coalesce(sums.maintenance_checks, 0),
           coalesce(sums.maintenance_failures, 0),
           coalesce(sums.maintenance_degraded, 0),
           coalesce(sums.invalid_checks, 0),
           times.eligible_ms, times.maintenance_ms, times.judged_ms, times.degraded_ms,
           times.down_ms, times.checks_due, times.time_estimated,
           %(coverage_line)s::smallint,
           coalesce(maps.latency, jsonb_build_object()),
           coalesce(maps.passing, jsonb_build_object()),
           coalesce(maps.codes, jsonb_build_object()),
           coalesce(maps.causes, jsonb_build_object())
    FROM time_per_day AS times
    LEFT JOIN counts_per_day AS sums USING (monitor_id, day, team_key)
    LEFT JOIN maps_per_day AS maps USING (monitor_id, day, team_key)
    ORDER BY 1, 2, 3
"""


def start_of(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=UTC)


def statement(
    first: date, last: date, now: datetime, ids: list[int] | None = None
) -> tuple[str, dict[str, Any]]:
    """DAILY over the days from `first` to `last`, of every monitor alive in them,
    deleted ones included, or of those of `ids`; up to `now`."""
    by_hour, params = _time("hour", first, last, now, ids)
    line = settings.PULSE_LOW_COVERAGE_PERCENT
    return DAILY.format(time=by_hour), {**params, "coverage_line": line}


# Postgres runs no CTE that nothing reads: neither the checks nor `time`. A check stands
# only for monitored time, but an hour summed up can be one nobody monitored: a check
# saved after its monitor's deletion.
WITH_A_ROW = """
    WITH {time}
    SELECT monitor_id FROM monitored
    UNION
    SELECT id FROM picked WHERE EXISTS (
        SELECT FROM check_hours
        WHERE monitor_id = picked.id AND judged_ms IS NOT NULL
          AND hour >= %(start)s::timestamptz
          AND hour < least((SELECT raw_from FROM cut), %(until)s::timestamptz)
    )
    {waiting}
"""


def with_a_row(first: date, last: date, now: datetime) -> tuple[str, dict[str, Any]]:
    """The monitors statement() has a row of, without computing one."""
    ctes, params = _time("day", first, last, now)
    waiting = "UNION SELECT monitor_id FROM still_waiting" if params["waiting"] else ""
    return WITH_A_ROW.format(time=ctes, waiting=waiting), params


def _time(
    unit: Literal["hour", "day"],
    first: date,
    last: date,
    now: datetime,
    ids: list[int] | None = None,
) -> tuple[str, dict[str, Any]]:
    start, end = start_of(first), start_of(last) + DAY
    alive = Monitor.all_objects.filter(
        Q() if ids is None else Q(pk__in=ids),
        Q(deleted_at__isnull=True) | Q(deleted_at__gte=start),
        created_at__lt=end,
    )
    return uptime.time_statement(alive, start, min(end, now), unit)


def figures(first: date, last: date, now: datetime | None = None) -> list[DayFigures]:
    """One row per monitor, day and team, ordered so; a monitor alive in a day with
    no check in it gets its row of no data."""
    sql, params = statement(first, last, now or timezone.now())
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return [DayFigures.of_row(row) for row in cursor.fetchall()]


def horizon(now: datetime) -> date:
    """The oldest day kept."""
    return now.date() - timedelta(days=settings.PULSE_DAILY_ROLLUP_DAYS)


def rolled_until() -> date | None:
    """Every day up to this one that had a monitor alive is in check_days. None:
    none is yet. The newest row marks it: days are rolled up oldest first, in one
    statement each run."""
    newest: date | None = CheckDay.objects.aggregate(newest=Max("day"))["newest"]
    return newest


# Two or three looks into an index for each monitor. A monitor's first period starts at
# its creation, as in timeline.ALIVE; one that began and ended inside an hour is in
# folded_hours.
FIRST_ALIVE = """
SELECT min(CASE
           WHEN last_begun.id IS NULL
           THEN greatest(monitors.created_at, %(start)s)
           WHEN last_begun.until IS NULL OR last_begun.until > %(start)s
           THEN %(start)s
           ELSE least(
               (SELECT min(since) FROM monitor_interval_periods
                WHERE monitor_id = monitors.id AND since > %(start)s),
               (SELECT min(hour) FROM folded_hours
                WHERE monitor_id = monitors.id AND hour >= %(start)s)
           )
       END)
FROM monitors
LEFT JOIN LATERAL (
    SELECT id, until FROM monitor_interval_periods
    WHERE monitor_id = monitors.id AND since <= %(start)s
    ORDER BY since DESC, id DESC LIMIT 1
) AS last_begun ON true
WHERE deleted_at IS NULL OR deleted_at >= %(start)s
"""


def first_day_alive(first: date) -> date | None:
    """The first day from `first` a monitor was alive on: the days before hold no
    figures. None when no monitor is alive from `first`."""
    with connection.cursor() as cursor:
        cursor.execute(FIRST_ALIVE, {"start": start_of(first)})
        ((moment,),) = cursor.fetchall()
    return None if moment is None else moment.astimezone(UTC).date()


def roll_up_days(now: datetime | None = None) -> int:
    """Store the complete days not stored yet, oldest first and DAYS_PER_RUN at
    most; days nobody was monitored in are skipped. Returns the rows written. Run
    in rollup.hourly(), after retention.roll_up(): every hour of a day is summed up
    once it has settled. A day waits, with those after it, while the time of one of
    its hours waits for its estimate: a stored day never changes."""
    now = now or timezone.now()
    last = retention.start_of_hour(now - retention.SETTLE).date() - DAY
    newest = rolled_until()
    first = first_day_alive(max(horizon(now), newest + DAY if newest else horizon(now)))
    if first is None:
        return 0
    last = min(last, first + (DAYS_PER_RUN - 1) * DAY)
    if waiting := estimates.first_missing():
        last = min(last, waiting.astimezone(UTC).date() - DAY)
    if first > last:
        return 0
    sql, params = statement(first, last, now)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO check_days ({COLUMNS}) {sql}"
            " ON CONFLICT ON CONSTRAINT uq_check_day DO NOTHING",
            params,
        )
        return int(cursor.rowcount)


def forget_days(now: datetime | None = None) -> int:
    """Delete the days older than the horizon, and what no day kept needs: the team
    and interval periods, folded hours, purged monitors and incident summaries that
    ended before it, then the target versions. Returns the days deleted."""
    oldest_kept = horizon(now or timezone.now())
    start = start_of(oldest_kept)
    delete_at_once(MonitorTeamPeriod.objects.filter(until__lt=start))
    # A monitor's first period stays while there are later ones: only it starts at the
    # monitor's creation (timeline.ALIVE).
    of_its_monitor = MonitorIntervalPeriod.objects.filter(
        monitor_id=OuterRef("monitor_id")
    )
    delete_at_once(
        MonitorIntervalPeriod.objects.filter(
            Exists(of_its_monitor.filter(since__lt=OuterRef("since")))
            | ~Exists(of_its_monitor.exclude(pk=OuterRef("pk"))),
            until__lt=start,
        )
    )
    delete_at_once(FoldedHour.objects.filter(hour__lt=start))
    delete_at_once(IncidentSummary.objects.filter(resolved_at__lt=start))
    delete_at_once(PurgedMonitor.objects.filter(deleted_at__lt=start))
    target_history.forget(oldest_kept)
    return delete_at_once(CheckDay.objects.filter(day__lt=oldest_kept))
