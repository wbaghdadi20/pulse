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
from fractions import Fraction
from typing import Any, Literal

from django.conf import settings
from django.db import connection
from django.db.models import BigIntegerField, F, Max, Q, Sum
from django.db.models.functions import Cast

from core.errors import InvalidInputError
from teams.models import Team, TeamTargetVersion

from . import daily, latency, target_history, targets, uptime
from .errors import DaysNotStoredYet
from .models import (
    CheckDay,
    IncidentClosedReason,
    IncidentKind,
    Monitor,
    MonitorTargetVersion,
    PurgedMonitor,
)
from .target_history import Stretch
from .uptime import percent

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
    "A target is met when availability is at or above it; below the coverage "
    "required, or with no observed time, there is no verdict.",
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


# --- figures ---------------------------------------------------------------------


@dataclass
class Figures:
    """Time and counts summed over days, for one monitor in one team or in all."""

    time: uptime.Time = uptime.NO_TIME
    # The newest day with some time estimated.
    estimated_on: date | None = None
    # Each day's coverage line, a percent, times its eligible time (docs/adr/0065).
    required: int = 0
    checks: int = 0
    failures: int = 0
    maintenance_checks: int = 0
    maintenance_failures: int = 0
    invalid_checks: int = 0
    latency_buckets: Counter[int] = field(default_factory=Counter)
    error_counts: Counter[str] = field(default_factory=Counter)

    def add(self, other: Figures) -> None:
        self.time += other.time
        self.required += other.required
        self.estimated_on = max(
            filter(None, (self.estimated_on, other.estimated_on)), default=None
        )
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


COUNTS = [
    "checks",
    "failures",
    "maintenance_checks",
    "maintenance_failures",
    "invalid_checks",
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
    (SELECT 1 AS choice, team_id FROM monitor_team_periods
     WHERE monitor_id = i.monitor_id AND since <= i.opened_at
     ORDER BY since DESC, id DESC LIMIT 1)
    UNION ALL
    (SELECT 2, team_id FROM monitor_team_periods
     WHERE monitor_id = i.monitor_id
     ORDER BY since, id LIMIT 1)
    ORDER BY choice LIMIT 1
) AS period ON true
WHERE i.opened_at < %s AND (i.resolved_at IS NULL OR i.resolved_at > %s)
"""

type Key = tuple[int, int | None]


class ByTarget:
    """The figures of each stretch of days with one target (docs/adr/0065, part 3),
    of the monitors or of the teams, by the monitors in it."""

    def __init__(self, stretches: dict[int, list[Stretch]]) -> None:
        self._stretches = stretches
        self._figures: dict[tuple[int, date], dict[int, Figures]] = {
            (owner, each.since): defaultdict(Figures)
            for owner, of_owner in stretches.items()
            for each in of_owner
        }

    def add(self, owner: int, since: date | None, monitor: int, part: Figures) -> None:
        """`since`: the first day of the version in force, one with a target or not."""
        if since and (members := self._figures.get((owner, since))) is not None:
            members[monitor].add(part)

    def add_day(self, owner: int, day: date, monitor: int, part: Figures) -> None:
        for stretch in self._stretches.get(owner, ()):
            if stretch.first <= day <= stretch.last:
                self.add(owner, stretch.since, monitor, part)

    def of(self, owner: int) -> list[tuple[Stretch, dict[int, Figures]]]:
        """Those with a day of a monitor in them, oldest first."""
        return [
            (stretch, members)
            for stretch in self._stretches.get(owner, ())
            if (members := self._figures[owner, stretch.since])
        ]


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


def _figures(
    period: Period, team: TeamFilter, now: datetime
) -> tuple[dict[Key, Figures], ByTarget, ByTarget]:
    """Per monitor and team, the period's days summed: those rolled up from
    check_days, the others computed. Then the same days by each monitor's own target,
    and by each team's."""
    found: dict[Key, Figures] = defaultdict(Figures)
    days = period.first, period.last
    of_monitor = ByTarget(
        target_history.stretches(MonitorTargetVersion, "monitor_id", *days)
    )
    of_team = ByTarget(target_history.stretches(TeamTargetVersion, "team_id", *days))

    newest = daily.rolled_until()
    last_rolled = min(period.last, newest) if newest else period.first - daily.DAY
    rolled = CheckDay.objects.filter(
        _rolled_filter(team), day__gte=period.first, day__lte=last_rolled
    )
    summed = (
        rolled.annotate(
            monitor_version=target_history.version_of_day(
                MonitorTargetVersion, "monitor_id"
            ),
            team_version=target_history.version_of_day(TeamTargetVersion, "team_id"),
        )
        .values("monitor_id", "team_id", "monitor_version", "team_version")
        .annotate(
            **{f"sum_{name}": Sum(name) for name in [*COUNTS, *uptime.TIME_FIELDS]},
            estimated_on=Max("day", filter=Q(time_estimated=True)),
            required=Sum(Cast("eligible_ms", BigIntegerField()) * F("coverage_line")),
        )
        .order_by()
    )
    for summed_up in summed:
        row: dict[str, Any] = dict(summed_up)
        part = Figures(
            time=uptime.Time(**{n: row[f"sum_{n}"] for n in uptime.TIME_FIELDS}),
            estimated_on=row["estimated_on"],
            required=row["required"],
            **{name: row[f"sum_{name}"] for name in COUNTS},
        )
        monitor_id, team_id = row["monitor_id"], row["team_id"]
        found[(monitor_id, team_id)].add(part)
        of_monitor.add(monitor_id, row["monitor_version"], monitor_id, part)
        if team_id is not None:
            of_team.add(team_id, row["team_version"], monitor_id, part)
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
                part = Figures(
                    time=day.time,
                    estimated_on=day.day if day.time_estimated else None,
                    required=day.coverage_line * day.eligible_ms,
                    **{name: getattr(day, name) for name in COUNTS},
                    latency_buckets=Counter(
                        {int(k): v for k, v in day.latency_buckets.items()}
                    ),
                    error_counts=Counter(day.error_counts),
                )
                found[(day.monitor_id, day.team_id)].add(part)
                of_monitor.add_day(day.monitor_id, day.day, day.monitor_id, part)
                if day.team_id is not None:
                    of_team.add_day(day.team_id, day.day, day.monitor_id, part)
    return found, of_monitor, of_team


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


def _monitors(ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """Name and deletion of each monitor, deleted or purged or neither. A purged
    monitor has no name."""
    wanted = list(ids)
    found: dict[int, dict[str, Any]] = {
        pk: {"name": None, "deleted_at": deleted_at}
        for pk, deleted_at in PurgedMonitor.objects.filter(pk__in=wanted).values_list(
            "id", "deleted_at"
        )
    }
    found |= {
        pk: {"name": name, "deleted_at": deleted_at}
        for pk, name, deleted_at in Monitor.all_objects.filter(
            pk__in=wanted
        ).values_list("id", "name", "deleted_at")
    }
    return found


# By the index, newest first, until a period in one of the teams a monitor has rows
# for: each hour's rows go to the team it began in, so within the last hour or so.
LAST_TEAMS = """
SELECT monitor_id, (
    SELECT coalesce(team_id, 0) FROM monitor_team_periods AS periods
    WHERE periods.monitor_id = had.monitor_id AND since < had.until
      AND coalesce(team_id, 0) = ANY (had.team_keys)
    ORDER BY since DESC, id DESC LIMIT 1
)
FROM (
    SELECT monitor_id, min(until) AS until, array_agg(team_key) AS team_keys
    FROM unnest(%s::bigint[], %s::bigint[], %s::timestamptz[])
        AS each (monitor_id, team_key, until)
    GROUP BY monitor_id
) AS had
"""


def _last_teams(
    teams_of: dict[int, set[int | None]],
    about: dict[int, dict[str, Any]],
    end: datetime,
) -> dict[int, int | None]:
    """Of the teams each monitor has rows for, the one it was in last: a move in the
    period's last hour counts that hour in the team it left (daily.DAILY)."""
    last = {
        pk: min(teams, key=lambda team: (team is None, team))
        for pk, teams in teams_of.items()
    }
    moved = [
        (pk, team or 0, min(end, about.get(pk, {}).get("deleted_at") or end))
        for pk, teams in teams_of.items()
        if len(teams) > 1
        for team in teams
    ]
    if moved:
        with connection.cursor() as cursor:
            cursor.execute(
                LAST_TEAMS, [list(column) for column in zip(*moved, strict=True)]
            )
            last |= {
                pk: key or None for pk, key in cursor.fetchall() if key is not None
            }
    return last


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


def _mean(values: list[Fraction]) -> Fraction | None:
    return sum(values, Fraction(0)) / len(values) if values else None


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


def _coverage_of_all(members: dict[int, Figures]) -> dict[str, Any]:
    everyone = members.values()
    time = sum((each.time for each in everyone), uptime.NO_TIME)
    return _coverage(time, sum(each.required for each in everyone))


def _availability(members: dict[int, Figures]) -> Fraction | None:
    """The mean of its monitors', those with observed time: what a target judges."""
    ratios = (each.time.availability for each in members.values())
    return _mean([ratio for ratio in ratios if ratio is not None])


@dataclass
class Group:
    """The monitors of an aggregate, each with its figures in it."""

    members: dict[int, Figures] = field(default_factory=dict)
    incidents: list[IncidentSpan] = field(default_factory=list)


def _aggregate(
    group: Group, names: dict[int, str | None], period: Period
) -> dict[str, Any]:
    ratios = {
        pk: ratio
        for pk, figures in group.members.items()
        if (ratio := figures.time.availability) is not None
    }
    worst = min(ratios, key=lambda pk: (ratios[pk], pk), default=None)
    availability = _availability(group.members)
    times = [each.time for each in group.members.values()]
    time = sum(times, uptime.NO_TIME)
    slow = [each.slow for each in times if each.slow is not None]
    return {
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
        "slow_percent": percent(_mean(slow)),
        "maintenance_percent": percent(time.maintenance),
        **_coverage_of_all(group.members),
        "incidents": incident_figures(group.incidents, period),
    }


def _team(
    pk: int,
    group: Group,
    name: str | None,
    names: dict[int, str | None],
    by_target: ByTarget,
    period: Period,
) -> dict[str, Any]:
    """A team deleted since has no name."""
    return {
        "id": pk,
        "name": name,
        **_aggregate(group, names, period),
        "targets": [_team_target(*each) for each in by_target.of(pk)],
    }


def _team_target(stretch: Stretch, members: dict[int, Figures]) -> dict[str, Any]:
    """Each member with time to observe must have been observed enough, one with no
    result at all included: missing data is never success. The team's own coverage
    would let nine well observed monitors hide a tenth."""
    low = sorted(
        pk
        for pk, each in members.items()
        if each.time.eligible_ms and _coverage(each.time, each.required)["low_coverage"]
    )
    availability = _availability(members)
    verdict = targets.judge_team(
        availability,
        stretch.target,
        low=bool(low),
        estimated=any(each.estimated_on for each in members.values()),
    )
    return {
        "from": stretch.first,
        "to": stretch.last,
        **verdict,
        "availability_ratio": _ratio(availability),
        "availability_percent": percent_text(availability),
        **_coverage_of_all(members),
        "low_coverage_monitors": low,
    }


def _monitor_target(stretch: Stretch, figures: Figures) -> dict[str, Any]:
    time = figures.time
    coverage = _coverage(time, figures.required)
    verdict = targets.judge_monitor(
        time,
        stretch.target,
        low=coverage["low_coverage"],
        estimated=figures.estimated_on is not None,
    )
    return {
        "from": stretch.first,
        "to": stretch.last,
        **verdict,
        "availability_ratio": _ratio(time.availability),
        "availability_percent": percent_text(time.availability),
        **coverage,
    }


def _monitor(
    pk: int,
    figures: Figures,
    about: dict[str, Any] | None,
    team: int | None,
    incidents: list[IncidentSpan],
    by_target: ByTarget,
    period: Period,
) -> dict[str, Any]:
    buckets = figures.latency_buckets
    time = figures.time
    return {
        "id": pk,
        "name": about["name"] if about else None,
        "team": team,
        "deleted_at": about["deleted_at"] if about else None,
        "availability_ratio": _ratio(time.availability),
        "availability_percent": percent_text(time.availability),
        "judged_checks": figures.judged,
        "down_checks": figures.down,
        "invalid_checks": figures.invalid_checks,
        "slow_percent": percent(time.slow),
        "maintenance_percent": percent(time.maintenance),
        **_coverage(time, figures.required),
        "observed_minutes": uptime.minutes_down_to(time.judged_ms),
        "down_minutes": uptime.minutes_up_to(time.down_ms),
        "unobserved_minutes": uptime.minutes_up_to(time.unobserved_ms),
        "checks": figures.checks,
        "checks_due": time.checks_due,
        "completion_percent": percent(
            time.completion(figures.checks + figures.invalid_checks)
        ),
        "p95_latency_ms": round(latency.percentile(buckets, 0.95)) if buckets else None,
        "top_errors": [
            {"error_type": name, "checks": count}
            for name, count in sorted(
                figures.error_counts.items(), key=lambda entry: (-entry[1], entry[0])
            )[:TOP_ERRORS]
        ],
        "incidents": incident_figures(incidents, period),
        "targets": [
            _monitor_target(stretch, own[pk]) for stretch, own in by_target.of(pk)
        ],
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
    named = [
        ("The organization", organization),
        *((f"Team {team['name'] or team['id']}", team) for team in teams),
        *((f"Monitor {each['name'] or each['id']}", each) for each in monitors),
    ]
    return [
        f"{who}: it had no time to observe."
        if figures["coverage_required_percent"] is None
        else f"{who}: coverage is below the {figures['coverage_required_percent']:g}% "
        "required for this period."
        for who, figures in named
        if figures["low_coverage"]
    ]


def report(period: Period, team: TeamFilter, now: datetime) -> dict[str, Any]:
    """The answer of GET /reliability/: `team` an id checked already, "none" for
    organization level, None for all."""
    found, of_monitor_target, of_team_target = _figures(period, team, now)
    incidents = _incidents(period, team)
    about = _monitors(pk for pk, _ in found)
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

    team_names = dict(
        Team.objects.filter(pk__in=list(by_team)).values_list("id", "name")
    )
    teams = _ordered(
        (
            _team(
                team_id,
                group,
                team_names.get(team_id),
                names,
                of_team_target,
                period,
            )
            for team_id, group in by_team.items()
        ),
        name=lambda each: each["name"],
        pk=lambda each: each["id"],
    )
    last_team = _last_teams(teams_of, about, period.end)
    monitors = _ordered(
        (
            _monitor(
                pk,
                figures,
                about.get(pk),
                last_team[pk],
                of_monitor[pk],
                of_monitor_target,
                period,
            )
            for pk, figures in whole.items()
        ),
        name=lambda each: each["name"],
        pk=lambda each: each["id"],
    )
    organization = _aggregate(Group(dict(whole), incidents), names, period)
    notes = [*NOTES, *_low_coverage_notes(organization, teams, monitors)]
    if without_team:
        notes.append(
            f"{len(without_team)} of the monitors were in no team for some or all of "
            "the period: they count in the organization's figures only."
        )
    estimated = [each.estimated_on for each in whole.values() if each.estimated_on]
    if estimated:
        notes.append(
            f"Some time before {max(estimated) + daily.DAY} is estimated from hourly "
            "counts: Pulse did not record how long each check stood for then."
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
