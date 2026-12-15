"""The reliability report (docs/adr/0055): availability, slowness, maintenance,
coverage and incidents per monitor, per team and for the organization, over 7, 30
or 90 UTC days or a UTC calendar month. Days already rolled up are read from
check_days; the others are computed by the statement that rolls them up
(monitors/daily.py), so a day reads the same either way."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal

from django.conf import settings
from django.contrib.postgres.expressions import ArraySubquery
from django.db import connection
from django.db.models import OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce, Least

from core.errors import InvalidInputError
from teams.models import Team

from . import daily, latency, targets
from .errors import DaysNotStoredYet
from .models import (
    CheckDay,
    IncidentClosedReason,
    IncidentKind,
    Monitor,
    MonitorTeamPeriod,
    PurgedMonitor,
)

WINDOWS_DAYS = [7, 30, 90]
DEFAULT_DAYS = 30
MONTHS_BACK = 12
MONTH = re.compile(r"^([0-9]{4})-(0[1-9]|1[0-2])$")
TOP_ERRORS = 3
# Days of a period computed in the request at most: today, yesterday until the
# roll-up stores it, and one missed run.
LIVE_DAYS = 3
NEARLY_ALL = Fraction(9999, 10000)

type TeamFilter = int | Literal["none"] | None

NOTES = [
    "Availability counts checks: the share of each monitor's judged checks that "
    "were not down.",
    "A team's and the organization's availability and slow share are the mean of "
    "their monitors', each monitor counting once whatever its interval.",
    "Each monitor is measured over its own lifetime: from its creation, to its "
    "deletion if it was deleted.",
    "Degraded checks count as up; they make the slow share.",
    "Checks during maintenance are left out of availability; the share of "
    "monitor-hours in maintenance is given beside it.",
    "Time without checks is never counted as up: coverage says how many "
    "monitor-hours had a recent result.",
    "Incident time is in monitor-seconds: two monitors down for an hour make two "
    "hours.",
    "A monitor's past stays with the team it was in then: checks by the hour, "
    "incidents by the moment they opened.",
    "Days and months are UTC.",
    "A target is met when availability is at or above it; below the coverage line, "
    "or with no judged check, there is no verdict.",
    "Targets are the ones set now: changing one changes the verdict of past periods.",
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


# --- figures ---------------------------------------------------------------------


@dataclass
class Figures:
    """Counts summed over days, for one monitor in one team or in all."""

    checks: int = 0
    failures: int = 0
    degraded: int = 0
    maintenance_checks: int = 0
    maintenance_failures: int = 0
    maintenance_degraded: int = 0
    invalid_checks: int = 0
    hours_counted: int = 0
    hours_maintenance: int = 0
    hours_covered: int = 0
    latency_buckets: Counter[int] = field(default_factory=Counter)
    error_counts: Counter[str] = field(default_factory=Counter)

    def add(self, other: Figures) -> None:
        for name in COUNTS:
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.latency_buckets.update(other.latency_buckets)
        self.error_counts.update(other.error_counts)

    @property
    def judged(self) -> int:
        return self.checks - self.maintenance_checks

    @property
    def down(self) -> int:
        return self.failures - self.maintenance_failures

    @property
    def ratio(self) -> Fraction | None:
        """Of the judged checks, those not down."""
        return Fraction(self.judged - self.down, self.judged) if self.judged else None

    @property
    def slow(self) -> Fraction | None:
        """Of the passing judged checks, those degraded."""
        passing = self.judged - self.down
        if not passing:
            return None
        return Fraction(self.degraded - self.maintenance_degraded, passing)


COUNTS = [
    "checks",
    "failures",
    "degraded",
    "maintenance_checks",
    "maintenance_failures",
    "maintenance_degraded",
    "invalid_checks",
    "hours_counted",
    "hours_maintenance",
    "hours_covered",
]

ROLLED_MAPS = """
SELECT days.monitor_id, days.team_id, kinds.kind, entry.key, sum(entry.value::int)
FROM ({days}) AS days
CROSS JOIN LATERAL (VALUES
    ('bucket', days.latency_buckets),
    ('cause', days.error_counts)
) AS kinds (kind, counts)
CROSS JOIN LATERAL jsonb_each_text(kinds.counts) AS entry
GROUP BY 1, 2, 3, 4
"""

# Each incident overlapping the period, a purged monitor's included, with the team
# its monitor was in when it opened: the newest period started by then, else the
# monitor's first (a monitor's first period starts a moment after its creation).
INCIDENTS = """
SELECT i.monitor_id, i.kind, i.opened_at, i.resolved_at, i.closed_reason,
       period.team_id
FROM (
    SELECT monitor_id, kind, opened_at, resolved_at, closed_reason FROM incidents
    UNION ALL
    SELECT monitor_id, kind, opened_at, resolved_at, closed_reason
    FROM incident_summaries
) AS i
LEFT JOIN LATERAL (
    SELECT p.team_id FROM monitor_team_periods AS p
    WHERE p.monitor_id = i.monitor_id
    ORDER BY p.since <= i.opened_at DESC,
             CASE WHEN p.since <= i.opened_at THEN p.since END DESC,
             p.since
    LIMIT 1
) AS period ON true
WHERE i.opened_at < %s AND (i.resolved_at IS NULL OR i.resolved_at > %s)
"""

type Key = tuple[int, int | None]


def _in(team: TeamFilter) -> Callable[[int | None], bool]:
    if team is None:
        return lambda _: True
    if team == "none":
        return lambda team_id: team_id is None
    return lambda team_id: team_id == team


def _rolled_filter(team: TeamFilter) -> Q:
    if team is None:
        return Q()
    if team == "none":
        return Q(team_id__isnull=True)
    return Q(team_id=team)


def _figures(period: Period, team: TeamFilter, now: datetime) -> dict[Key, Figures]:
    """Per monitor and team, the period's days summed: those rolled up from
    check_days, the others computed."""
    found: dict[Key, Figures] = defaultdict(Figures)
    newest = daily.rolled_until()
    last_rolled = min(period.last, newest) if newest else period.first - daily.DAY
    rolled = CheckDay.objects.filter(
        _rolled_filter(team), day__gte=period.first, day__lte=last_rolled
    )
    summed = (
        rolled.values("monitor_id", "team_id")
        .annotate(**{f"sum_{name}": Sum(name) for name in COUNTS})
        .values_list("monitor_id", "team_id", *(f"sum_{name}" for name in COUNTS))
        .order_by()
    )
    for monitor_id, team_id, *sums in summed:
        found[(monitor_id, team_id)] = Figures(**dict(zip(COUNTS, sums, strict=True)))
    inner, params = (
        rolled.values("monitor_id", "team_id", "latency_buckets", "error_counts")
        .order_by()
        .query.sql_with_params()
    )
    with connection.cursor() as cursor:
        cursor.execute(ROLLED_MAPS.format(days=inner), params)
        for monitor_id, team_id, kind, key, count in cursor.fetchall():
            figures = found[(monitor_id, team_id)]
            if kind == "bucket":
                figures.latency_buckets[int(key)] += count
            else:
                figures.error_counts[key] += count
    first_live = daily.first_day_alive(max(period.first, last_rolled + daily.DAY))
    if first_live is not None and first_live <= period.last:
        if (period.last - first_live).days >= LIVE_DAYS:
            raise DaysNotStoredYet
        wanted = _in(team)
        for day in daily.figures(first_live, period.last, now):
            if wanted(day.team_id):
                found[(day.monitor_id, day.team_id)].add(
                    Figures(
                        **{name: getattr(day, name) for name in COUNTS},
                        latency_buckets=Counter(
                            {int(k): v for k, v in day.latency_buckets.items()}
                        ),
                        error_counts=Counter(day.error_counts),
                    )
                )
    return found


@dataclass(frozen=True)
class IncidentSpan:
    monitor_id: int
    kind: str
    opened_at: datetime
    resolved_at: datetime | None
    ending: str | None
    team_id: int | None


def _incidents(period: Period, team: TeamFilter) -> list[IncidentSpan]:
    wanted = _in(team)
    with connection.cursor() as cursor:
        cursor.execute(INCIDENTS, [period.end, period.start])
        return [
            IncidentSpan(
                monitor_id,
                kind,
                opened_at,
                resolved_at,
                None
                if resolved_at is None
                else closed_reason or IncidentClosedReason.RECOVERED.value,
                team_id,
            )
            for monitor_id, kind, opened_at, resolved_at, closed_reason, team_id in (
                cursor.fetchall()
            )
            if wanted(team_id)
        ]


def _monitors(ids: Iterable[int], period: Period) -> dict[int, dict[str, Any]]:
    """Name, deletion, target and teams of each monitor, deleted or purged or
    neither: the teams of its periods started before the period's end, newest first.
    A purged monitor has no name and no target."""
    teams = ArraySubquery(
        MonitorTeamPeriod.objects.filter(
            monitor_id=OuterRef("pk"),
            since__lt=Least(
                Value(period.end), Coalesce(OuterRef("deleted_at"), Value(period.end))
            ),
        )
        .order_by("-since")
        .values("team_id")
    )
    wanted = list(ids)
    found: dict[int, dict[str, Any]] = {
        pk: {
            "name": None,
            "deleted_at": deleted_at,
            "availability_target": None,
            "teams": newest_first,
        }
        for pk, deleted_at, newest_first in PurgedMonitor.objects.filter(pk__in=wanted)
        .annotate(teams=teams)
        .values_list("id", "deleted_at", "teams")
    }
    found |= {
        pk: {
            "name": name,
            "deleted_at": deleted_at,
            "availability_target": target,
            "teams": newest_first,
        }
        for pk, name, deleted_at, target, newest_first in Monitor.all_objects.filter(
            pk__in=wanted
        )
        .annotate(teams=teams)
        .values_list("id", "name", "deleted_at", "availability_target", "teams")
    }
    return found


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


def floored(share: Fraction | None) -> float | None:
    """As a percent, floored to two decimals: never rounded up."""
    return None if share is None else math.floor(share * 10000) / 100


def _ratio(ratio: Fraction | None) -> float | None:
    return None if ratio is None else float(ratio)


def _share(part: int, whole: int) -> Fraction | None:
    return Fraction(part, whole) if whole else None


def _mean(values: list[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


def _low(covered: int, counted: int) -> bool:
    return (
        not counted
        or Fraction(covered, counted) * 100 < settings.PULSE_LOW_COVERAGE_PERCENT
    )


def _seconds(span: timedelta) -> int:
    return math.floor(span.total_seconds())


def incident_figures(incidents: list[IncidentSpan], period: Period) -> dict[str, Any]:
    """Per kind: those overlapping the period, their time inside it, and how the
    ones that ended in it ended."""
    shown = {}
    for kind in IncidentKind.values:
        mine = [each for each in incidents if each.kind == kind]
        inside = [
            min(each.resolved_at or period.end, period.end)
            - max(each.opened_at, period.start)
            for each in mine
        ]
        ended = [
            each
            for each in mine
            if each.resolved_at is not None and each.resolved_at <= period.end
        ]
        recovered = [
            each.resolved_at - each.opened_at
            for each in ended
            if each.ending == IncidentClosedReason.RECOVERED
            and each.resolved_at is not None
        ]
        shown[kind] = {
            "count": len(mine),
            "open": len(mine) - len(ended),
            "recovered": len(recovered),
            "closed_by_deletion": sum(
                each.ending == IncidentClosedReason.MONITOR_DELETED for each in ended
            ),
            "total_seconds": _seconds(sum(inside, timedelta())),
            "longest_seconds": _seconds(max(inside, default=timedelta())),
            "mean_seconds_to_resolve": _seconds(
                sum(recovered, timedelta()) / len(recovered)
            )
            if recovered
            else None,
        }
    return shown


@dataclass
class Group:
    """The monitors of an aggregate, each with its figures in it."""

    members: dict[int, Figures] = field(default_factory=dict)
    incidents: list[IncidentSpan] = field(default_factory=list)


def _aggregate(
    group: Group, names: dict[int, str | None], period: Period
) -> tuple[dict[str, Any], Fraction | None]:
    """Its figures, and its exact availability: the mean a team's target judges."""
    ratios = {
        pk: figures.ratio
        for pk, figures in group.members.items()
        if figures.ratio is not None
    }
    worst = min(ratios, key=lambda pk: (ratios[pk], pk), default=None)
    availability = _mean(list(ratios.values()))
    counted = sum(each.hours_counted for each in group.members.values())
    covered = sum(each.hours_covered for each in group.members.values())
    maintenance = sum(each.hours_maintenance for each in group.members.values())
    slow = [each.slow for each in group.members.values() if each.slow is not None]
    shown = {
        "monitors": len(group.members),
        "availability_ratio": _ratio(availability),
        "availability_percent": percent_text(availability),
        "worst_monitor": None
        if worst is None
        else {
            "id": worst,
            "name": names.get(worst),
            "availability_ratio": _ratio(ratios[worst]),
            "availability_percent": percent_text(ratios[worst]),
        },
        "slow_percent": floored(_mean(slow)),
        "maintenance_percent": floored(_share(maintenance, counted + maintenance)),
        "coverage_percent": floored(_share(covered, counted)),
        "low_coverage": _low(covered, counted),
        "incidents": incident_figures(group.incidents, period),
    }
    return shown, availability


def _team(
    pk: int,
    group: Group,
    row: tuple[str, Decimal | None] | None,
    names: dict[int, str | None],
    period: Period,
) -> dict[str, Any]:
    """A team deleted since has no row: no name, no target."""
    name, target = row or (None, None)
    figures, availability = _aggregate(group, names, period)
    return {
        "id": pk,
        "name": name,
        **figures,
        "target": targets.judge_team(availability, target, figures["low_coverage"]),
    }


def _monitor(
    pk: int,
    figures: Figures,
    about: dict[str, Any] | None,
    team: int | None,
    incidents: list[IncidentSpan],
    period: Period,
) -> dict[str, Any]:
    buckets = figures.latency_buckets
    low = _low(figures.hours_covered, figures.hours_counted)
    return {
        "id": pk,
        "name": about["name"] if about else None,
        "team": team,
        "deleted_at": about["deleted_at"] if about else None,
        "availability_ratio": _ratio(figures.ratio),
        "availability_percent": percent_text(figures.ratio),
        "judged_checks": figures.judged,
        "down_checks": figures.down,
        "invalid_checks": figures.invalid_checks,
        "slow_percent": floored(figures.slow),
        "maintenance_percent": floored(
            _share(
                figures.hours_maintenance,
                figures.hours_counted + figures.hours_maintenance,
            )
        ),
        "coverage_percent": floored(
            _share(figures.hours_covered, figures.hours_counted)
        ),
        "low_coverage": low,
        "hours_without_checks": figures.hours_counted - figures.hours_covered,
        "checks": figures.checks,
        "p95_latency_ms": round(latency.percentile(buckets, 0.95)) if buckets else None,
        "top_errors": [
            {"error_type": name, "checks": count}
            for name, count in sorted(
                figures.error_counts.items(), key=lambda entry: (-entry[1], entry[0])
            )[:TOP_ERRORS]
        ],
        "incidents": incident_figures(incidents, period),
        "target": targets.judge_monitor(
            figures.ratio,
            about["availability_target"] if about else None,
            low,
            hours_covered=figures.hours_covered,
            hours_counted=figures.hours_counted,
        ),
    }


def _ordered[T](
    items: Iterable[T], name: Callable[[T], str | None], pk: Callable[[T], int]
) -> list[T]:
    return sorted(
        items, key=lambda item: (name(item) is None, name(item) or "", pk(item))
    )


def _low_coverage_notes(
    organization: dict[str, Any],
    teams: list[dict[str, Any]],
    monitors: list[dict[str, Any]],
) -> list[str]:
    below = f"coverage is below {settings.PULSE_LOW_COVERAGE_PERCENT}%"
    notes = []
    if organization["low_coverage"]:
        notes.append(f"The organization: {below}, or it had no monitor-hour to judge.")
    notes += [
        f"Team {team['name'] or team['id']}: {below}, or it had no monitor-hour "
        "to judge."
        for team in teams
        if team["low_coverage"]
    ]
    notes += [
        f"Monitor {monitor['name'] or monitor['id']}: {below}, or it had no hour "
        "outside maintenance."
        for monitor in monitors
        if monitor["low_coverage"]
    ]
    return notes


def _last_team(rows: set[int | None], about: dict[str, Any] | None) -> int | None:
    """Of the teams a monitor has rows for, the one it was in last: a move in the
    period's last hour counts that hour in the team it left (daily.DAILY)."""
    newest_first = about["teams"] if about else []
    found = [team for team in newest_first if team in rows]
    return found[0] if found else min(rows, key=lambda team: (team is None, team))


def report(period: Period, team: TeamFilter, now: datetime) -> dict[str, Any]:
    """The answer of GET /reliability/: `team` an id checked already, "none" for
    organization level, None for all."""
    found = _figures(period, team, now)
    incidents = _incidents(period, team)
    about = _monitors({pk for pk, _ in found}, period)
    names = {pk: each["name"] for pk, each in about.items()}

    whole: dict[int, Figures] = defaultdict(Figures)
    by_team: dict[int, Group] = defaultdict(Group)
    without_team: set[int] = set()
    teams_of: dict[int, set[int | None]] = defaultdict(set)
    for (pk, team_id), figures in found.items():
        whole[pk].add(figures)
        teams_of[pk].add(team_id)
        if team_id is None:
            without_team.add(pk)
        else:
            by_team[team_id].members[pk] = figures
    of_monitor: dict[int, list[IncidentSpan]] = defaultdict(list)
    for incident in incidents:
        of_monitor[incident.monitor_id].append(incident)
        if incident.team_id is not None:
            by_team[incident.team_id].incidents.append(incident)

    team_rows = {
        pk: (name, target)
        for pk, name, target in Team.objects.filter(pk__in=list(by_team)).values_list(
            "id", "name", "availability_target"
        )
    }
    teams = _ordered(
        (
            _team(team_id, group, team_rows.get(team_id), names, period)
            for team_id, group in by_team.items()
        ),
        name=lambda each: each["name"],
        pk=lambda each: each["id"],
    )
    monitors = _ordered(
        (
            _monitor(
                pk,
                figures,
                about.get(pk),
                _last_team(teams_of[pk], about.get(pk)),
                of_monitor[pk],
                period,
            )
            for pk, figures in whole.items()
        ),
        name=lambda each: each["name"],
        pk=lambda each: each["id"],
    )
    organization, _ = _aggregate(Group(dict(whole), incidents), names, period)
    notes = [*NOTES, *_low_coverage_notes(organization, teams, monitors)]
    if without_team:
        notes.append(
            f"{len(without_team)} of the monitors were in no team for some or all of "
            "the period: they count in the organization's figures only."
        )
    if any(each["name"] is None for each in monitors):
        notes.append(PURGED_NOTE)
    return {
        "period": period.shown(),
        "notes": notes,
        "organization": organization,
        "teams": teams,
        "monitors_without_team": len(without_team),
        "monitors": monitors,
    }
