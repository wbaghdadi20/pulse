"""Data retention for checks: every hour is summed up into check_hours, then the
raw rows older than PULSE_RAW_CHECK_DAYS are deleted. The hourly rows are deleted
too once no window reads them, so neither table grows with time.

Why, and what it costs: docs/adr/0024-check-retention.md
"""

from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.db.models import Min, QuerySet
from django.utils import timezone

from core.db import delete_at_once, lock_not_granted, time_out_lock_waits

from .latency import BUCKET_SQL
from .models import Check, CheckHour, CheckOutcome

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

# One statement, so the sums never leave Postgres and are taken from one snapshot.
# Run again over the same hours it replaces their rows with the same numbers.
ROLL_UP = f"""
    WITH hour_checks AS MATERIALIZED (
        SELECT monitor_id,
               date_trunc('hour', checked_at, 'UTC') AS hour,
               {BUCKET_SQL} AS bucket,
               outcome, during_maintenance, status_code, error_type
        FROM checks
        WHERE checked_at >= %s AND checked_at < %s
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
        FROM hour_checks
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
            FROM hour_checks
            WHERE status_code IS NOT NULL
            GROUP BY 1, 2, 3
        ) AS codes
        GROUP BY 1, 2
    ),
    per_cause AS (
        SELECT monitor_id, hour, jsonb_object_agg(error_type, n) AS error_counts
        FROM (
            SELECT monitor_id, hour, error_type, count(*) AS n
            FROM hour_checks
            WHERE error_type IS NOT NULL
            GROUP BY 1, 2, 3
        ) AS causes
        GROUP BY 1, 2
    )
    INSERT INTO check_hours (
        monitor_id, hour, checks, failures, degraded,
        maintenance_checks, maintenance_failures, maintenance_degraded,
        latency_buckets, passing_latency_buckets, status_counts, error_counts
    )
    SELECT monitor_id, hour, checks, failures, degraded,
           maintenance_checks, maintenance_failures, maintenance_degraded,
           latency_buckets,
           coalesce(passing_latency_buckets, '{{}}'),
           coalesce(status_counts, '{{}}'),
           coalesce(error_counts, '{{}}')
    FROM per_hour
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
        error_counts = EXCLUDED.error_counts
"""


def hourly() -> tuple[int, int, int] | None:
    """roll_up, prune and forget in one transaction. None: a lock was not granted
    within ROLL_UP_LOCK_TIMEOUT_MS, and nothing changed."""
    try:
        with transaction.atomic():
            time_out_lock_waits(
                connection, ROLL_UP_LOCK_TIMEOUT_MS, transaction_only=True
            )
            return roll_up(), prune(), forget()
    except OperationalError as exc:
        if lock_not_granted(exc):
            return None
        raise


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
    """rolled_up_until() is the hour after this one; uptime.coverage() reads it
    inside its own statement."""
    return CheckHour.objects.order_by("-hour").values_list("hour", flat=True)[:1]


def roll_up(now: datetime | None = None) -> int:
    """Sum up every finished hour not summed up yet. Returns the rows written."""
    until = start_of_hour((now or timezone.now()) - SETTLE)
    start = rolled_up_until()
    if start is None:
        oldest = Check.objects.aggregate(oldest=Min("checked_at"))["oldest"]
        if oldest is None:
            return 0
        start = start_of_hour(oldest)
    if start >= until:
        return 0
    with connection.cursor() as cursor:
        cursor.execute(ROLL_UP, [start, until])
        return int(cursor.rowcount)


def prune(now: datetime | None = None) -> int:
    """Delete the checks kept long enough, never one whose hour is not summed up."""
    rolled = rolled_up_until()
    if rolled is None:
        return 0
    kept_from = start_of_hour(
        (now or timezone.now()) - timedelta(days=settings.PULSE_RAW_CHECK_DAYS)
    )
    return delete_at_once(Check.objects.filter(checked_at__lt=min(rolled, kept_from)))


def forget(now: datetime | None = None) -> int:
    """Delete the hourly rows older than any window reads."""
    oldest_read = start_of_hour((now or timezone.now()) - HOURS_KEPT)
    return delete_at_once(CheckHour.objects.filter(hour__lt=oldest_read))
