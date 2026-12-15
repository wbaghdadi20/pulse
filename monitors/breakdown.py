"""A monitor's checks by outcome, status class and code, and cause, over the window
uptime reads (uptime.Window), added up by Postgres. Classes are summed from the codes
here: the hourly rows keep codes only (docs/adr/0038)."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import Any, Self

from django.db import connection
from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.expressions import RawSQL
from django.db.models.functions import TruncDate

from core.db import PercentileCont

from . import latency, uptime
from .models import Check, CheckHour, CheckOutcome, Monitor

STATUS_CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx", "other")
CORRECT = (CheckOutcome.UP, CheckOutcome.DEGRADED)
PASSING = Q(outcome__in=CORRECT)
# Each check of an hour summed up since codes and causes are kept has a code or a
# cause; an hour summed up before has neither (docs/adr/0038, 2026-12-03).
KEEPS_CODES = ~Q(status_counts={}, error_counts={})

# Every hour's four jsonb counts unpacked and added up per day and key, in Postgres.
# The ORM builds the inner query (which hours); it has no way to say jsonb_each_text.
HOURLY_COUNTS = """
    SELECT kinds.kind, hours.day, entry.key, sum(entry.value::int)::int
    FROM ({hours}) AS hours
    CROSS JOIN LATERAL (VALUES
        ('code', hours.status_counts),
        ('cause', hours.error_counts),
        ('bucket', hours.latency_buckets),
        ('passing_bucket', hours.passing_latency_buckets)
    ) AS kinds (kind, counts)
    CROSS JOIN LATERAL jsonb_each_text(kinds.counts) AS entry
    GROUP BY 1, 2, 3
"""


def status_class(code: int) -> str:
    return "other" if code >= 600 else f"{code // 100}xx"


def name_of(code: int) -> str | None:
    try:
        return HTTPStatus(code).phrase
    except ValueError:
        return None


@dataclass
class Counts:
    """What some checks add up to: one UTC day's, or the whole window's. The buckets
    are those of monitors/latency.py, of every check and of correct answers. Every
    count but `invalid` is of judged checks (docs/adr/0057)."""

    checks: int = 0
    degraded: int = 0
    down: int = 0
    maintenance: int = 0
    maintenance_down: int = 0
    no_response: int = 0
    codes: Counter[int] = field(default_factory=Counter)
    causes: Counter[str] = field(default_factory=Counter)
    buckets: Counter[int] = field(default_factory=Counter)
    passing_buckets: Counter[int] = field(default_factory=Counter)
    invalid: int = 0

    def __iadd__(self, other: Self) -> Self:
        for name, value in vars(other).items():
            setattr(self, name, getattr(self, name) + value)
        return self

    @property
    def up(self) -> int:
        return self.checks - self.degraded - self.down

    def outcomes(self) -> dict[str, int]:
        return {
            "up": self.up,
            "degraded": self.degraded,
            "down": self.down,
            "invalid": self.invalid,
        }

    def status_classes(self) -> dict[str, int]:
        classes = dict.fromkeys(STATUS_CLASSES, 0)
        for code, checks in self.codes.items():
            classes[status_class(code)] += checks
        return classes


def read(monitor: Monitor, days: int, per_day: bool, now: datetime) -> dict[str, Any]:
    window = uptime.Window.last(days, now)
    of = Q(monitor=monitor)
    if window.rolled is None:
        checks = window.checks(of)
        by_day = _counted(window.every_check(of))
        whole = _whole(by_day)
        p95_all, p95_passing = _p95(checks)
        p95_per_day = _p95_passing_per_day(checks) if per_day else {}
    else:
        by_day = _summed_up(window.hours(of))
        for day, counts in _counted(window.every_check(of), buckets=True).items():
            by_day[day] += counts
        whole = _whole(by_day)
        p95_all = _percentile(whole.buckets)
        p95_passing = _percentile(whole.passing_buckets)
        p95_per_day = (
            {day: _percentile(c.passing_buckets) for day, c in by_day.items()}
            if per_day
            else {}
        )

    covered = uptime.coverage(Q(pk=monitor.pk), window.start, now).get(monitor.pk, {})
    shares = uptime.summarise(
        None
        if p95_all is None
        else uptime.Totals(
            checks=whole.checks,
            failures=whole.down,
            maintenance_checks=whole.maintenance,
            maintenance_failures=whole.maintenance_down,
            p95_latency_ms=p95_all,
        ),
        uptime.in_all(covered),
    )
    correct = whole.up + whole.degraded
    return {
        "days": days,
        "from": window.start,
        "to": now,
        "checks": whole.checks,
        "outcomes": whole.outcomes(),
        "uptime_percent": shares["uptime_percent"],
        "maintenance_percent": shares["maintenance_percent"],
        "coverage_percent": shares["coverage_percent"],
        "hours_without_checks": shares["hours_without_checks"],
        "slow_percent": round(whole.degraded / correct * 100, 2) if correct else None,
        "status_classes": whole.status_classes(),
        "status_codes": [
            {"code": code, "name": name_of(code), "checks": whole.codes[code]}
            for code in sorted(whole.codes)
        ],
        "no_response": whole.no_response,
        "errors": {cause: whole.causes[cause] for cause in Check.ErrorType.values},
        "p95_latency_ms": {
            "all": shares["p95_latency_ms"],
            "passing": _ms(p95_passing),
        },
        "per_day": [
            {
                "date": day,
                "checks": by_day[day].checks,
                "outcomes": by_day[day].outcomes(),
                "status_classes": by_day[day].status_classes(),
                "p95_latency_ms": {"passing": _ms(p95_per_day.get(day))},
                **_covered(covered.get(day, uptime.NO_COVERAGE)),
            }
            for day in _days(window.start, now, by_day)
        ]
        if per_day
        else None,
    }


def _whole(by_day: dict[date, Counts]) -> Counts:
    whole = Counts()
    for counts in by_day.values():
        whole += counts
    return whole


def _days(start: datetime, now: datetime, by_day: dict[date, Counts]) -> list[date]:
    first, last = start.astimezone(UTC).date(), now.astimezone(UTC).date()
    calendar = {first + timedelta(days=n) for n in range((last - first).days + 1)}
    return sorted(calendar | set(by_day))


def _covered(coverage: uptime.Coverage) -> dict[str, Any]:
    return {
        "coverage_percent": uptime.percent_covered(coverage),
        "hours_without_checks": coverage.counted - coverage.covered,
    }


def _ms(latency_ms: float | None) -> int | None:
    return None if latency_ms is None else round(latency_ms)


def _percentile(buckets: Counter[int]) -> float | None:
    return latency.percentile(buckets, uptime.P95) if buckets else None


def _counted(
    checks: QuerySet[Check], *, buckets: bool = False
) -> defaultdict[date, Counts]:
    columns = ["day", "outcome", "during_maintenance", "status_code", "error_type"]
    rows = checks.annotate(day=TruncDate("checked_at", tzinfo=UTC))
    if buckets:
        rows = rows.annotate(bucket=RawSQL(latency.BUCKET_SQL, []))
        columns.append("bucket")
    by_day: defaultdict[date, Counts] = defaultdict(Counts)
    for row in rows.values(*columns).annotate(n=Count("*")):
        counts, n = by_day[row["day"]], row["n"]
        if row["outcome"] == CheckOutcome.INVALID:
            counts.invalid += n
            continue
        down = row["outcome"] == CheckOutcome.DOWN
        counts.checks += n
        counts.down += n if down else 0
        counts.degraded += n if row["outcome"] == CheckOutcome.DEGRADED else 0
        if row["during_maintenance"]:
            counts.maintenance += n
            counts.maintenance_down += n if down else 0
        if row["status_code"] is None:
            counts.no_response += n
        else:
            counts.codes[row["status_code"]] += n
        if row["error_type"] is not None:
            counts.causes[row["error_type"]] += n
        if buckets:
            counts.buckets[row["bucket"]] += n
            if row["outcome"] in CORRECT:
                counts.passing_buckets[row["bucket"]] += n
    return by_day


def _summed_up(hours: QuerySet[CheckHour]) -> defaultdict[date, Counts]:
    hours = hours.annotate(day=TruncDate("hour", tzinfo=UTC))
    by_day: defaultdict[date, Counts] = defaultdict(Counts)
    coded: dict[date, int] = {}
    for row in hours.values("day").annotate(
        total=Sum("checks"),
        failed=Sum("failures"),
        slow=Sum("degraded"),
        in_maintenance=Sum("maintenance_checks"),
        failed_in_maintenance=Sum("maintenance_failures"),
        coded=Sum("checks", filter=KEEPS_CODES),
        not_judged=Sum("invalid_checks"),
    ):
        counts = by_day[row["day"]]
        counts.checks = row["total"]
        counts.down = row["failed"]
        counts.degraded = row["slow"]
        counts.maintenance = row["in_maintenance"]
        counts.maintenance_down = row["failed_in_maintenance"]
        counts.invalid = row["not_judged"]
        coded[row["day"]] = row["coded"] or 0

    inner, params = hours.values(
        "day",
        "status_counts",
        "error_counts",
        "latency_buckets",
        "passing_latency_buckets",
    ).query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(HOURLY_COUNTS.format(hours=inner), params)
        for kind, day, key, n in cursor.fetchall():
            counts = by_day[day]
            if kind == "code":
                counts.codes[int(key)] += n
            elif kind == "cause":
                counts.causes[key] += n
            elif kind == "bucket":
                counts.buckets[int(key)] += n
            else:
                counts.passing_buckets[int(key)] += n

    for day, counts in by_day.items():
        counts.no_response = coded[day] - sum(counts.codes.values())
    return by_day


def _p95(checks: QuerySet[Check]) -> tuple[float | None, float | None]:
    p95 = checks.aggregate(
        all=PercentileCont("latency_ms", uptime.P95),
        passing=PercentileCont("latency_ms", uptime.P95, filter=PASSING),
    )
    return p95["all"], p95["passing"]


def _p95_passing_per_day(checks: QuerySet[Check]) -> dict[date, float | None]:
    rows = (
        checks.annotate(day=TruncDate("checked_at", tzinfo=UTC))
        .values("day")
        .annotate(p95=PercentileCont("latency_ms", uptime.P95, filter=PASSING))
    )
    return {row["day"]: row["p95"] for row in rows}
