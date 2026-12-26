"""The reliability report (docs/adr/0055): availability, slowness, maintenance,
coverage and incidents per monitor, per team and for the organization, over 7, 30
or 90 UTC days or a UTC calendar month. Days already rolled up are read from
check_days; the others are computed by the statement that rolls them up
(monitors/daily.py), so a day reads the same either way."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from django.conf import settings
from django.db import DatabaseError, connection, transaction

from core.db import statements_timed_out, timed_out
from core.errors import InvalidInputError
from teams.models import TeamTargetVersion

from . import daily, latency, target_history, targets, uptime
from .errors import ReportTooSlow
from .models import IncidentKind, MonitorTargetVersion
from .report_sums import Owner, Row, Sums, TeamFilter
from .target_history import Stretch
from .uptime import percent

WINDOWS_DAYS = [7, 30, 90]
DEFAULT_DAYS = 30
MONTHS_BACK = 12
MONTH = re.compile(r"^([0-9]{4})-(0[1-9]|1[0-2])$")
TOP_ERRORS = 3
# A request runs four of the large statements at most, and gunicorn kills a worker
# after 60 s (gunicorn.conf.py): the database must have stopped by then.
STATEMENT_MS = 12_000
NEARLY_ALL = Fraction(9999, 10000)

NOTES = [
    "Each check counts for the time until the next one, at most its interval plus 10 "
    "seconds. Availability is the share of that time that was not down.",
    "A team's and the organization's availability and slow share are the mean of "
    "their monitors', each monitor counting once whatever its interval.",
    "Each monitor is measured over its own lifetime: from its creation, to its "
    "deletion if it was deleted.",
    "Degraded time counts as up; its share of the time up is the slow share.",
    "Time during maintenance is left out of availability; its share is given beside it.",
    "Time no check stands for is unobserved: never up, never down. Coverage is the "
    "share of eligible time that was observed.",
    "The coverage required of a period is the mean of its days' own, each weighing its "
    "eligible time. A day keeps the setting it was stored with, soon after it ended.",
    "Incident time is in monitor-seconds: two monitors down for an hour make two "
    "hours.",
    "A monitor's past stays with the team it was in then: time and checks by the hour, "
    "incidents by the moment they opened.",
    "Days and months are UTC.",
    "A target is met when availability is at or above it. There is no verdict below "
    "the coverage required, with no observed time, or with some of the time estimated.",
    "A target applies from the UTC day after it was set; each stretch of days with one "
    "target has its own verdict.",
    "A team has no verdict while one of its monitors was observed too little.",
    "A monitor's budget minutes are the down share of its observed minutes, not "
    "incident time; a team's budget is a share of its mean availability.",
    "A missed target is information, not a contractual SLA.",
]
PURGED_NOTE = (
    "A monitor shown without a name was purged after its deletion: its figures and "
    "incidents are kept, its name is not."
)


# --- the period ------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime
    first: date
    last: date
    days: int | None
    month: str | None

    def shown(self) -> dict[str, Any]:
        return {
            "from": self.start,
            "to": self.end,
            "days": self.days,
            "month": self.month,
        }


def _month_moved(month: date, by: int) -> date:
    year, index = divmod(month.year * 12 + month.month - 1 + by, 12)
    return date(year, index + 1, 1)


def _text(month: date) -> str:
    return f"{month.year:04}-{month.month:02}"


def period(days: int | None, month: str | None, now: datetime) -> Period:
    """The days asked for: the last `days` UTC days, today included up to now, or
    a UTC month among the current one and the MONTHS_BACK before it, whose days
    are still kept (PULSE_DAILY_ROLLUP_DAYS)."""
    today = now.date()
    if month is None:
        count = days or DEFAULT_DAYS
        first = today - timedelta(days=count - 1)
        return Period(daily.start_of(first), now, first, today, count, None)
    newest = today.replace(day=1)
    by_months = _month_moved(newest, -MONTHS_BACK)
    oldest = by_months
    while oldest < daily.horizon(now):
        oldest = _month_moved(oldest, 1)
    given = MONTH.match(month)
    asked = date(int(given[1]), int(given[2]), 1) if given else None
    if asked is None or asked < by_months or asked > newest:
        raise InvalidInputError(
            f"Give a month from {_text(oldest)} to {_text(newest)}, as YYYY-MM.",
            field="month",
        )
    if asked < oldest:
        raise InvalidInputError(
            f"Figures are kept {settings.PULSE_DAILY_ROLLUP_DAYS} days: give a month "
            f"from {_text(oldest)} to {_text(newest)}.",
            field="month",
        )
    following = _month_moved(asked, 1)
    if asked == newest:
        return Period(daily.start_of(asked), now, asked, today, None, month)
    return Period(
        daily.start_of(asked),
        daily.start_of(following),
        asked,
        following - timedelta(days=1),
        None,
        month,
    )


# --- what is shown ---------------------------------------------------------------


def percent_text(ratio: Fraction | None) -> str | None:
    """Floored to two decimals; "99.99+" above 99.99% and below 100%; "100.00" only
    when nothing was down."""
    if ratio is None:
        return None
    if ratio == 1:
        return "100.00"
    if ratio > NEARLY_ALL:
        return "99.99+"
    hundredths = math.floor(ratio * 10000)
    return f"{hundredths // 100}.{hundredths % 100:02}"


def _ratio(ratio: Fraction | None) -> float | None:
    return None if ratio is None else float(ratio)


def _coverage(time: uptime.Time, required: int) -> dict[str, Any]:
    """Judged by the exact figures, never by the two percents shown."""
    eligible = time.eligible_ms
    return {
        "coverage_percent": percent(time.coverage),
        "coverage_required_percent": percent(Fraction(required, eligible * 100))
        if eligible
        else None,
        "low_coverage": not eligible or time.judged_ms * 100 < required,
    }


def _incidents(of_kind: dict[str, Row]) -> dict[str, Any]:
    """Per kind: those overlapping the period, their time inside it, and how the
    ones that ended in it ended."""
    shown = {}
    for kind in IncidentKind.values:
        row = of_kind.get(kind)
        shown[kind] = {
            "count": row["count"] if row else 0,
            "open": row["count"] - row["ended"] if row else 0,
            "recovered": row["recovered"] if row else 0,
            "closed_by_deletion": row["closed_by_deletion"] if row else 0,
            "total_seconds": math.floor(row["total_s"]) if row else 0,
            "longest_seconds": math.floor(row["longest_s"]) if row else 0,
            "mean_seconds_to_resolve": math.floor(row["resolving_s"] / row["recovered"])
            if row and row["recovered"]
            else None,
        }
    return shown


def _time(row: Row) -> uptime.Time:
    return uptime.Time(**{name: int(row[name] or 0) for name in uptime.TIME_FIELDS})


def _required(row: Row) -> int:
    return int(row["required"] or 0)


def _mean(shares: Decimal | None, of: int) -> Fraction | None:
    return Fraction(shares) / of if shares is not None else None


def _availability(row: Row) -> Fraction | None:
    """The mean of its monitors', those with observed time: what a target judges."""
    down = _mean(row["down_shares"], row["measured"])
    return None if down is None else 1 - down


def _aggregate(row: Row, incidents: dict[str, Row]) -> dict[str, Any]:
    availability = _availability(row)
    time = _time(row)
    worst = row["worst"]
    return {
        "monitors": row["monitors"] or 0,
        "availability_ratio": _ratio(availability),
        "availability_percent": percent_text(availability),
        "worst_monitor": None
        if worst is None
        else {
            "id": worst,
            "name": row["worst_name"],
            "availability_ratio": _ratio(1 - Fraction(row["worst_down"])),
            "availability_percent": percent_text(1 - Fraction(row["worst_down"])),
        },
        "slow_percent": percent(_mean(row["slow_shares"], row["measured_up"])),
        "maintenance_percent": percent(time.maintenance),
        **_coverage(time, _required(row)),
        "incidents": _incidents(incidents),
    }


def _team_target(stretch: Stretch, row: Row) -> dict[str, Any]:
    """Each member with time to observe must have been observed enough, one with no
    result at all included: missing data is never success. The team's own coverage
    would let nine well observed monitors hide a tenth."""
    availability = _availability(row)
    verdict = targets.judge_team(
        availability,
        stretch.target,
        low=row["low_monitors"] > 0,
        estimated=row["estimated_on"] is not None,
    )
    return {
        "from": stretch.first,
        "to": stretch.last,
        **verdict,
        "availability_ratio": _ratio(availability),
        "availability_percent": percent_text(availability),
        **_coverage(_time(row), _required(row)),
        "low_coverage_monitors": row["low_named"] or [],
        "low_coverage_monitor_count": row["low_monitors"],
    }


def _monitor_target(stretch: Stretch, row: Row) -> dict[str, Any]:
    time = _time(row)
    coverage = _coverage(time, _required(row))
    verdict = targets.judge_monitor(
        time,
        stretch.target,
        low=coverage["low_coverage"],
        estimated=row["estimated_on"] is not None,
    )
    return {
        "from": stretch.first,
        "to": stretch.last,
        **verdict,
        "availability_ratio": _ratio(time.availability),
        "availability_percent": percent_text(time.availability),
        **coverage,
    }


@dataclass
class Maps:
    latency_buckets: Counter[int] = field(default_factory=Counter)
    error_counts: Counter[str] = field(default_factory=Counter)


def _maps(rows: list[Row]) -> dict[int, Maps]:
    found: dict[int, Maps] = defaultdict(Maps)
    for row in rows:
        of_monitor = found[row["monitor_id"]]
        if row["kind"] == "bucket":
            of_monitor.latency_buckets[int(row["key"])] = row["count"]
        else:
            of_monitor.error_counts[row["key"]] = row["count"]
    return found


def _monitor(
    row: Row, maps: Maps, incidents: dict[str, Row], judged: list[dict[str, Any]]
) -> dict[str, Any]:
    buckets = maps.latency_buckets
    time = _time(row)
    checks, invalid = int(row["checks"]), int(row["invalid_checks"])
    in_maintenance = int(row["maintenance_checks"])
    return {
        "id": row["id"],
        "name": row["name"],
        "team": row["team"],
        "deleted_at": row["deleted_at"],
        "availability_ratio": _ratio(time.availability),
        "availability_percent": percent_text(time.availability),
        "judged_checks": checks - in_maintenance,
        "down_checks": int(row["failures"]) - int(row["maintenance_failures"]),
        "invalid_checks": invalid,
        "slow_percent": percent(time.slow),
        "maintenance_percent": percent(time.maintenance),
        **_coverage(time, _required(row)),
        "observed_minutes": uptime.minutes_down_to(time.judged_ms),
        "down_minutes": uptime.minutes_up_to(time.down_ms),
        "unobserved_minutes": uptime.minutes_up_to(time.unobserved_ms),
        "checks": checks,
        "checks_due": time.checks_due,
        "completion_percent": percent(time.completion(checks + invalid)),
        "p95_latency_ms": round(latency.percentile(buckets, 0.95)) if buckets else None,
        "top_errors": [
            {"error_type": name, "checks": count}
            for name, count in sorted(
                maps.error_counts.items(), key=lambda entry: (-entry[1], entry[0])
            )[:TOP_ERRORS]
        ],
        "incidents": _incidents(incidents),
        "targets": judged,
    }


def _notes(row: Row, organization: dict[str, Any]) -> list[str]:
    notes = list(NOTES)
    if organization["coverage_required_percent"] is None:
        notes.append("The organization: it had no time to observe.")
    elif organization["low_coverage"]:
        notes.append(
            "The organization: coverage is below the "
            f"{organization['coverage_required_percent']:g}% required for this period."
        )
    if row["low_teams"] or row["low_monitors"]:
        notes.append(
            "Coverage is below what is required, or there was no time to observe, for "
            f"{row['low_teams']} of the teams and "
            f"{row['low_monitors']} of the monitors (`low_coverage`)."
        )
    if row["without_team"]:
        notes.append(
            f"{row['without_team']} of the monitors were in no team for some or all of "
            "the period: they count in the organization's figures only."
        )
    if row["estimated_on"]:
        notes.append(
            f"Some time before {row['estimated_on'] + daily.DAY} is estimated from "
            "hourly counts: Pulse did not record how long each check stood for then."
        )
    if row["without_name"]:
        notes.append(PURGED_NOTE)
    return notes


# --- the answers -----------------------------------------------------------------


def _read[T](
    period: Period, team: TeamFilter, now: datetime, shape: Callable[[Sums], T]
) -> T:
    """`team`: an id checked already, "none" for organization level, None for all."""
    try:
        with statements_timed_out(connection, STATEMENT_MS), transaction.atomic():
            return shape(
                Sums(period.first, period.last, period.start, period.end, team, now)
            )
    except DatabaseError as exc:
        if timed_out(exc):
            raise ReportTooSlow from exc
        raise


def _judged(
    sums: Sums, owner: Owner, ids: list[int], period: Period
) -> dict[int, list[dict[str, Any]]]:
    """Per team or monitor, each stretch with a day of a monitor in it, oldest first."""
    versions: target_history.Versions = MonitorTargetVersion
    judge = _monitor_target
    if owner == "team_id":
        versions, judge = TeamTargetVersion, _team_target
    found = target_history.stretches(versions, owner, ids, period.first, period.last)
    rows = sums.stretches(owner, sums.of.only(owner, ids)) if found else {}
    return {
        pk: [
            judge(stretch, row)
            for stretch in found.get(pk, ())
            if (row := rows.get((pk, stretch.since)))
        ]
        for pk in ids
    }


def report(period: Period, team: TeamFilter, now: datetime) -> dict[str, Any]:
    """The answer of GET /reliability/."""

    def shape(sums: Sums) -> dict[str, Any]:
        row = sums.organization()
        organization = _aggregate(row, sums.incidents("0", sums.of)[0])
        return {
            "period": period.shown(),
            "notes": _notes(row, organization),
            "organization": organization,
            "monitors_without_team": row["without_team"],
        }

    return _read(period, team, now, shape)


type Page = tuple[int, list[dict[str, Any]]]


def teams(
    period: Period, team: TeamFilter, now: datetime, limit: int, offset: int
) -> Page:
    """How many teams any monitor was in, or had an incident opened in, and a page of
    them, by name then id; a team deleted since has no name."""

    def shape(sums: Sums) -> Page:
        count, page = sums.teams(limit, offset)
        if not page:
            return count, []
        ids = [row["id"] for row in page]
        incidents = sums.incidents("team_id", sums.of.only("team_id", ids))
        judged = _judged(sums, "team_id", ids, period)
        return count, [
            {
                "id": row["id"],
                "name": row["name"],
                **_aggregate(row, incidents[row["id"]]),
                "targets": judged[row["id"]],
            }
            for row in page
        ]

    return _read(period, team, now, shape)


def monitors(
    period: Period, team: TeamFilter, now: datetime, limit: int, offset: int
) -> Page:
    """How many monitors had time in the period, and a page of them, by name then id."""

    def shape(sums: Sums) -> Page:
        count, page = sums.monitors(limit, offset)
        if not page:
            return count, []
        ids = [row["id"] for row in page]
        of = sums.of.only("monitor_id", ids)
        maps = _maps(sums.maps(of))
        incidents = sums.incidents("monitor_id", of)
        judged = _judged(sums, "monitor_id", ids, period)
        return count, [
            _monitor(row, maps[row["id"]], incidents[row["id"]], judged[row["id"]])
            for row in page
        ]

    return _read(period, team, now, shape)
