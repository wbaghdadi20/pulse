"""Data retention for checks: every hour is summed up into check_hours, then the
raw rows older than PULSE_RAW_CHECK_DAYS are deleted, except the few an open incident
still needs. The hourly rows are deleted too once no window reads them, so neither
table grows with time.

Why, and what it costs: docs/adr/0024-check-retention.md
"""

from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import connection
from django.db.models import F, Max, Min, Q, QuerySet
from django.utils import timezone

from core.db import delete_at_once

from . import timeline
from .latency import BUCKET_SQL
from .models import (
    Check,
    CheckHour,
    CheckOutcome,
    Incident,
    MonitorIntervalPeriod,
)

HOUR = timedelta(hours=1)
# A check is dated when its probe starts, and its row is written up to
# tasks.CHECK_TIME_LIMIT_S later. An hour is summed up only once it has been over
# for this long, so none of its checks is still on its way in.
SETTLE = timedelta(minutes=5)
# One day more than the longest window anything reads: 90 days, on the status page
# and the uptime endpoint. A test holds the two together.
HOURS_KEPT = timedelta(days=91)
ROLL_UP_LOCK_TIMEOUT_MS = 1000
UP = CheckOutcome.UP.value
DEGRADED = CheckOutcome.DEGRADED.value
DOWN = CheckOutcome.DOWN.value
INVALID = CheckOutcome.INVALID.value
LATENCY = Incident.Kind.LATENCY.value

# One statement, so the sums never leave Postgres and are taken from one snapshot.
# Run again over the same hours it replaces their rows with the same numbers.
# Every count is of judged checks only, invalid_checks of the rest (docs/adr/0057).
# The time (timeline.MEASURED) is that of every monitor's checks in these hours and of
# the newest one before them, whose slot may reach in. An hour of invalid checks only,
# or one a check of an earlier hour stands for, gets a row with checks = 0.
# So does an hour its monitor was deleted all through: the checks the previous release
# made in it count in nothing (docs/adr/0009, amended 2026-12-27). One dated before its
# monitor's creation, by a clock that is behind, counts in its hour's row, not in its
# day's.
ROLL_UP = f"""
    WITH picked AS (
        SELECT id, created_at FROM monitors
    ),
    cut AS (
        SELECT %(start)s::timestamptz AS raw_from,
               %(start)s::timestamptz
                   - interval '{int(timeline.LONGEST_SLOT.total_seconds())} seconds'
                   AS periods_from
    ),
    {timeline.ALIVE},
    {timeline.MEASURED},
    {timeline.monitored("hour")},
    hour_checks AS MATERIALIZED (
        SELECT monitor_id,
               date_trunc('hour', checked_at, 'UTC') AS hour,
               {BUCKET_SQL} AS bucket,
               outcome, during_maintenance, status_code, error_type
        FROM checks
        WHERE checked_at >= %(start)s AND checked_at < %(until)s
    ),
    checked_hours AS MATERIALIZED (
        SELECT monitor_id, hour, in_a_gap,
               CASE WHEN in_a_gap THEN 0 ELSE invalid END AS invalid_checks
        FROM (
            SELECT monitor_id, hour, invalid,
                   NOT alive AND bool_or(alive) OVER (
                       PARTITION BY monitor_id ORDER BY hour
                   ) AS in_a_gap
            FROM (
                SELECT monitor_id, hour, max(invalid) AS invalid, bool_or(alive) AS alive
                FROM (
                    SELECT monitor_id, hour,
                           count(*) FILTER (WHERE outcome = '{INVALID}') AS invalid,
                           false AS alive
                    FROM hour_checks
                    GROUP BY 1, 2
                    UNION ALL
                    SELECT monitor_id, starts, NULL, true
                    FROM monitored
                    UNION ALL
                    SELECT monitor_id,
                           date_trunc('hour', least(first_since, created_at), 'UTC'),
                           NULL, true
                    FROM earliest
                ) AS parts
                GROUP BY 1, 2
            ) AS each_hour
        ) AS in_order
        WHERE invalid IS NOT NULL
    ),
    judged AS (
        SELECT * FROM hour_checks
        WHERE outcome <> '{INVALID}' AND NOT EXISTS (
            SELECT FROM checked_hours
            WHERE in_a_gap AND checked_hours.monitor_id = hour_checks.monitor_id
              AND checked_hours.hour = hour_checks.hour
        )
    ),
    per_bucket AS (
        SELECT monitor_id, hour, bucket,
               count(*) AS n,
               count(*) FILTER (WHERE outcome IN ('{UP}', '{DEGRADED}')) AS passing,
               count(*) FILTER (WHERE outcome = '{DOWN}') AS down,
               count(*) FILTER (WHERE outcome = '{DEGRADED}') AS degraded,
               count(*) FILTER (WHERE during_maintenance) AS maintenance,
               count(*) FILTER (
                   WHERE during_maintenance AND outcome = '{DOWN}'
               ) AS maintenance_down,
               count(*) FILTER (
                   WHERE during_maintenance AND outcome = '{DEGRADED}'
               ) AS maintenance_degraded
        FROM judged
        GROUP BY 1, 2, 3
    ),
    per_hour AS (
        SELECT monitor_id, hour, sum(n) AS checks, sum(down) AS failures,
               sum(degraded) AS degraded, sum(maintenance) AS maintenance_checks,
               sum(maintenance_down) AS maintenance_failures,
               sum(maintenance_degraded) AS maintenance_degraded,
               jsonb_object_agg(bucket, n) AS latency_buckets,
               jsonb_object_agg(bucket, passing) FILTER (WHERE passing > 0)
                   AS passing_latency_buckets
        FROM per_bucket
        GROUP BY 1, 2
    ),
    per_code AS (
        SELECT monitor_id, hour, jsonb_object_agg(status_code, n) AS status_counts
        FROM (
            SELECT monitor_id, hour, status_code, count(*) AS n
            FROM judged
            WHERE status_code IS NOT NULL
            GROUP BY 1, 2, 3
        ) AS codes
        GROUP BY 1, 2
    ),
    per_cause AS (
        SELECT monitor_id, hour, jsonb_object_agg(error_type, n) AS error_counts
        FROM (
            SELECT monitor_id, hour, error_type, count(*) AS n
            FROM judged
            WHERE error_type IS NOT NULL
            GROUP BY 1, 2, 3
        ) AS causes
        GROUP BY 1, 2
    )
    INSERT INTO check_hours (
        monitor_id, hour, checks, failures, degraded,
        maintenance_checks, maintenance_failures, maintenance_degraded,
        latency_buckets, passing_latency_buckets, status_counts, error_counts,
        invalid_checks, judged_ms, down_ms, degraded_ms, maintenance_ms,
        time_estimated
    )
    SELECT monitor_id, hour,
           coalesce(checks, 0), coalesce(failures, 0), coalesce(degraded, 0),
           coalesce(maintenance_checks, 0), coalesce(maintenance_failures, 0),
           coalesce(maintenance_degraded, 0),
           coalesce(latency_buckets, '{{}}'),
           coalesce(passing_latency_buckets, '{{}}'),
           coalesce(status_counts, '{{}}'),
           coalesce(error_counts, '{{}}'),
           coalesce(invalid_checks, 0),
           coalesce(judged_ms, 0), coalesce(down_ms, 0), coalesce(degraded_ms, 0),
           coalesce(maintenance_ms, 0), false
    FROM per_hour
    FULL JOIN checked_hours USING (monitor_id, hour)
    FULL JOIN measured USING (monitor_id, hour)
    LEFT JOIN per_code USING (monitor_id, hour)
    LEFT JOIN per_cause USING (monitor_id, hour)
    ON CONFLICT (monitor_id, hour) DO UPDATE
    SET checks = EXCLUDED.checks,
        failures = EXCLUDED.failures,
        degraded = EXCLUDED.degraded,
        maintenance_checks = EXCLUDED.maintenance_checks,
        maintenance_failures = EXCLUDED.maintenance_failures,
        maintenance_degraded = EXCLUDED.maintenance_degraded,
        latency_buckets = EXCLUDED.latency_buckets,
        passing_latency_buckets = EXCLUDED.passing_latency_buckets,
        status_counts = EXCLUDED.status_counts,
        error_counts = EXCLUDED.error_counts,
        invalid_checks = EXCLUDED.invalid_checks,
        judged_ms = EXCLUDED.judged_ms,
        down_ms = EXCLUDED.down_ms,
        degraded_ms = EXCLUDED.degraded_ms,
        maintenance_ms = EXCLUDED.maintenance_ms,
        time_estimated = false
"""

# The newest hour with fewer checks left than were summed up. Never sum up again from
# what is left: prune() keeps some checks of an hour (an open incident's, the last day's).
LAST_PRUNED_HOUR = """
    SELECT max(check_hours.hour)
    FROM check_hours
    LEFT JOIN (
        SELECT monitor_id, date_trunc('hour', checked_at, 'UTC') AS hour,
               count(*) AS n
        FROM checks
        WHERE checked_at >= %(start)s
        GROUP BY 1, 2
    ) AS kept USING (monitor_id, hour)
    WHERE check_hours.hour >= %(start)s
      AND check_hours.checks + check_hours.invalid_checks > coalesce(kept.n, 0)
"""

# An open incident ends on its monitor's newest `recovery_passes` checks, however old,
# and a latency one on correct answers only: the same checks incident_rules reads, in
# the same order (docs/adr/0024). The first parameter is M, for an incident of the
# previous release, which stored none.
# An anti-join, not NOT IN: Postgres stops hashing NOT IN once it expects the list to
# outgrow work_mem, and then compares every deleted row with every kept one.
PRUNE = f"""
    WITH needed AS MATERIALIZED (
        SELECT newest.id
        FROM incidents
        CROSS JOIN LATERAL (
            SELECT checks.id
            FROM checks
            WHERE checks.monitor_id = incidents.monitor_id
              AND checks.outcome <> '{INVALID}'
              AND (incidents.kind <> '{LATENCY}' OR checks.outcome <> '{DOWN}')
            ORDER BY checks.checked_at DESC, checks.id DESC
            LIMIT coalesce(incidents.recovery_passes, %s)
        ) AS newest
        WHERE incidents.resolved_at IS NULL
    )
    DELETE FROM checks
    WHERE checked_at < %s
      AND NOT EXISTS (SELECT FROM needed WHERE needed.id = checks.id)
"""


def start_of_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def rolled_up_until() -> datetime | None:
    """Every hour before this moment is in check_hours. None: nothing is yet.

    The newest row marks it: roll_up() sums hours up oldest first and in one
    statement, so no hour before the newest one is missing.
    """
    newest = next(iter(newest_hour()), None)
    return None if newest is None else newest + HOUR


def newest_hour() -> QuerySet[CheckHour, datetime]:
    """rolled_up_until() is the hour after this one; uptime.TIME reads it
    inside its own statement."""
    return CheckHour.objects.order_by("-hour").values_list("hour", flat=True)[:1]


def _first_hour_to_measure() -> datetime | None:
    """Where the hours v0.2.0 summed up after a rollback begin, as far back as they can
    still be measured: since the interval history began, and after the last hour with
    checks deleted. None: there are none."""
    history_from = MonitorIntervalPeriod.objects.filter(
        Q(until__isnull=True) | Q(until__gt=F("since"))  # not of one already deleted
    ).aggregate(since=Min("since"))["since"]
    if history_from is None:
        return None
    start = start_of_hour(history_from)
    hours = CheckHour.objects.filter(hour__gte=start)
    if not hours.filter(judged_ms__isnull=True).exists():
        return None
    with connection.cursor() as cursor:
        cursor.execute(LAST_PRUNED_HOUR, {"start": start})
        ((pruned,),) = cursor.fetchall()
    if pruned is not None:
        start = pruned + HOUR
        hours = hours.filter(hour__gte=start)
    first = hours.filter(judged_ms__isnull=True).aggregate(hour=Min("hour"))["hour"]
    if first is None:
        return None
    # v0.2.0 wrote no row for an hour without a check: begin after the last hour of ours.
    ours = hours.filter(hour__lt=first).aggregate(hour=Max("hour"))["hour"]
    return start if ours is None else ours + HOUR


def roll_up(now: datetime | None = None) -> int:
    """Sum up every finished hour not summed up yet, and again those v0.2.0 summed up
    that can be measured. Returns the rows written."""
    until = start_of_hour((now or timezone.now()) - SETTLE)
    start = rolled_up_until()
    if start is None:
        oldest = Check.objects.aggregate(oldest=Min("checked_at"))["oldest"]
        if oldest is None:
            return 0
        start = start_of_hour(oldest)
    elif again := _first_hour_to_measure():
        start = min(start, again)
    if start >= until:
        return 0
    with connection.cursor() as cursor:
        cursor.execute(ROLL_UP, {"start": start, "until": until})
        return int(cursor.rowcount)


def prune(now: datetime | None = None) -> int:
    """Delete the checks kept long enough, never one whose hour is not summed up, nor
    one that may stand for part of the next hour to sum up, nor one an open incident
    still needs to end."""
    rolled = rolled_up_until()
    if rolled is None:
        return 0
    kept_from = start_of_hour(
        (now or timezone.now()) - timedelta(days=settings.PULSE_RAW_CHECK_DAYS)
    )
    needed_from = min(rolled - timeline.LONGEST_SLOT, kept_from)
    with connection.cursor() as cursor:
        cursor.execute(PRUNE, [settings.PULSE_OK_THRESHOLD, needed_from])
        return int(cursor.rowcount)


def forget(now: datetime | None = None) -> int:
    """Delete the hourly rows older than any window reads."""
    oldest_read = start_of_hour((now or timezone.now()) - HOURS_KEPT)
    return delete_at_once(CheckHour.objects.filter(hour__lt=oldest_read))
