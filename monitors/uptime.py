"""Uptime and latency, computed by Postgres. Used by the uptime endpoint and the status page."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import connection
from django.db.models import Aggregate, Count, Q, QuerySet, Sum
from django.db.models.expressions import RawSQL
from django.utils import timezone

from core.db import PercentileCont

from . import latency, retention
from .models import Check, CheckHour, CheckOutcome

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
    return {**_raw_counts(), "p95": PercentileCont("latency_ms", P95)}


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
        if self.rolled is None:
            return Check.objects.filter(of, checked_at__gt=self.start)
        return Check.objects.filter(of, checked_at__gte=self.rolled)

    def hours(self, of: Q) -> QuerySet[CheckHour]:
        if self.rolled is None:
            return CheckHour.objects.none()
        return CheckHour.objects.filter(of, hour__gte=self.start, hour__lt=self.rolled)


def totals(of: Q, days: int, now: datetime | None = None) -> dict[int, Totals]:
    """Per monitor id, over the last `days` days (Window). From hourly sums, the p95
    comes from latency buckets and is within 5% of the real one."""
    window = Window.last(days, now or timezone.now())
    if window.rolled is None:
        return _exact(window.checks(of))
    return _summed(window.hours(of), window.checks(of))


def summarise(totals: Totals | None) -> dict[str, Any]:
    """Rounded for display. No checks: nulls, not zeros. Uptime leaves out the checks
    run during maintenance, whose share is given next to it: null when every check
    was."""
    if totals is None:
        return {
            "uptime_percent": None,
            "maintenance_percent": None,
            "p95_latency_ms": None,
            "checks": 0,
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
    }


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
