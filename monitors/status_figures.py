"""What the status page says of each monitor's last days: its time and its p95. A day
stored in check_days is read there; the part of a day the window begins with, and the
days not stored yet, come from hours and checks (docs/adr/0009-status-page-cache.md,
amended 2026-12-27)."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from django.conf import settings
from django.db import connection
from django.db.models import Q, QuerySet, Sum

from . import daily, latency, retention, uptime
from .latency import BUCKET_SQL
from .models import CheckDay, CheckOutcome, Monitor
from .uptime import NO_TIME, TIME_FIELDS, Time

type Stretch = tuple[datetime, datetime]


@dataclass(frozen=True)
class Figures:
    time: Time = NO_TIME
    p95_latency_ms: float | None = None  # none judged: null


NOTHING = Figures()


@dataclass(frozen=True)
class Split:
    """A window as whole stored days, `first` to `last`, and the stretches around them."""

    first: date
    last: date
    before: Stretch
    after: Stretch

    @classmethod
    def of(cls, start: datetime, now: datetime) -> Split | None:
        """None when no day of the window is stored. How far days are stored is read
        once: one stored while the figures are read is still computed."""
        last = daily.rolled_until()
        first = start.date()
        if daily.start_of(first) < start:
            first += daily.DAY
        if last is None or last < first:
            return None
        return cls(
            first,
            last,
            (start, daily.start_of(first)),
            (daily.start_of(last + daily.DAY), now),
        )


def figures(of: Q, days: int, now: datetime) -> dict[int, Figures]:
    """Per monitor id, over uptime.Window.last(days, now); `of` picks live monitors.
    A monitor with no time and no check is left out."""
    monitors = Monitor.objects.filter(of)
    split = Split.of(uptime.start_of_window(days, now), now)
    time = _time(monitors, split) if split else uptime.time_in_all(of, days, now)
    p95: dict[int, float | None]
    if split and days > settings.PULSE_RAW_CHECK_DAYS:
        p95 = {**_p95(monitors, split)}
    else:  # nothing stored, or every check still there: then it is exact
        totals = uptime.totals(Q(monitor__in=monitors), days, now)
        p95 = {pk: each.p95_latency_ms for pk, each in totals.items()}
    return {pk: Figures(time.get(pk, NO_TIME), p95.get(pk)) for pk in {*time, *p95}}


def _time(monitors: QuerySet[Monitor], split: Split) -> dict[int, Time]:
    # Django refuses an annotation named like a model field.
    sums = {f"in_all_{name}": Sum(name) for name in TIME_FIELDS}
    stored = (
        CheckDay.objects.filter(
            monitor_id__in=monitors.values("id"),
            day__gte=split.first,
            day__lte=split.last,
        )
        .values_list("monitor_id")
        .annotate(**sums)
    )
    found = defaultdict(Time, {pk: Time(*in_all) for pk, *in_all in stored})
    for start, until in (split.before, split.after):
        if start < until:
            for pk, time in uptime.time_between(monitors, start, until).items():
                found[pk] += time
    return found


# How many judged checks each monitor has in each bucket. In one statement, the
# roll-up's end read inside it: hours summed up and checks deleted meanwhile move
# nothing. Each LATERAL ... OFFSET 0 reads one monitor's range of an index; without the
# fence Postgres pulls it into a join that can scan every row.
BUCKETS = f"""
    WITH picked AS ({{monitors}}),
    rolled AS (
        SELECT coalesce(
            ({{newest_hour}}) + interval '1 hour', '-infinity'
        ) AS until
    ),
    counted AS (
        SELECT days.*
        FROM picked
        CROSS JOIN LATERAL (
            SELECT monitor_id, latency_buckets FROM check_days
            WHERE monitor_id = picked.id AND day BETWEEN %(first)s AND %(last)s
            OFFSET 0
        ) AS days
        UNION ALL
        SELECT hours.*
        FROM picked
        CROSS JOIN (
            VALUES (%(before)s::timestamptz, %(before_until)s::timestamptz),
                   (%(after)s::timestamptz, (SELECT until FROM rolled))
        ) AS part (since, until)
        CROSS JOIN LATERAL (
            SELECT monitor_id, latency_buckets FROM check_hours
            WHERE monitor_id = picked.id
              AND hour >= part.since AND hour < part.until
            OFFSET 0
        ) AS hours
    )
    SELECT monitor_id, bucket, sum(n)::bigint
    FROM (
        SELECT monitor_id, entry.key::int AS bucket, entry.value::bigint AS n
        FROM counted, jsonb_each_text(latency_buckets) AS entry
        UNION ALL
        SELECT recent.monitor_id, recent.bucket, 1
        FROM picked
        CROSS JOIN LATERAL (
            SELECT monitor_id, {BUCKET_SQL} AS bucket FROM checks
            WHERE monitor_id = picked.id
              AND checked_at >= greatest(
                  (SELECT until FROM rolled), %(after)s::timestamptz
              )
              AND outcome <> '{CheckOutcome.INVALID.value}'
            OFFSET 0
        ) AS recent
    ) AS each
    GROUP BY 1, 2
"""


def _p95(monitors: QuerySet[Monitor], split: Split) -> dict[int, float]:
    """Within 5% of the exact one (monitors/latency.py), as every window longer than
    the raw checks are kept."""
    picked, params = uptime.picked(monitors)
    newest_hour, none = retention.newest_hour().query.sql_with_params()
    assert not none
    params |= {
        "first": split.first,
        "last": split.last,
        "before": split.before[0],
        "before_until": split.before[1],
        "after": split.after[0],
    }
    buckets: defaultdict[int, Counter[int]] = defaultdict(Counter)
    with connection.cursor() as cursor:
        cursor.execute(BUCKETS.format(monitors=picked, newest_hour=newest_hour), params)
        for monitor_id, bucket, count in cursor:
            buckets[monitor_id][bucket] = count
    return {
        pk: latency.percentile(of_one, uptime.P95) for pk, of_one in buckets.items()
    }
