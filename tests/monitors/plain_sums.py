"""report_sums.Sums again, in plain Python over rows held in memory: slow, and easy to
read. test_report_sums.py holds the SQL to it on random histories."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from fractions import Fraction
from typing import Any, Literal

from monitors import daily, uptime
from monitors.models import (
    CheckDay,
    Incident,
    IncidentClosedReason,
    IncidentSummary,
    Monitor,
    MonitorTargetVersion,
    MonitorTeamPeriod,
    PurgedMonitor,
)
from monitors.report_sums import COUNTS, LOW_NAMED, Of, Owner, Row, TeamFilter
from teams.models import Team, TeamTargetVersion

ADDED = [*COUNTS, *uptime.TIME_FIELDS]


class PlainSums:
    def __init__(
        self,
        first: date,
        last: date,
        start: datetime,
        end: datetime,
        team: TeamFilter,
        now: datetime,
    ) -> None:
        self.of = Of(team)
        self.start, self.end = start, end
        rolled = daily.rolled_until()
        stored_to = min(last, rolled) if rolled else first - daily.DAY
        self.days: list[Any] = list(
            CheckDay.objects.filter(day__gte=first, day__lte=stored_to)
        )
        if stored_to < last:
            self.days += daily.figures(max(first, stored_to + daily.DAY), last, now)
        self.names = dict(Monitor.all_objects.values_list("pk", "name"))
        self.deleted = dict(Monitor.all_objects.values_list("pk", "deleted_at")) | dict(
            PurgedMonitor.objects.values_list("pk", "deleted_at")
        )
        self.periods = defaultdict(list)
        for period in MonitorTeamPeriod.objects.order_by("since", "pk"):
            self.periods[period.monitor_id].append(period)

    # --- the parts ----------------------------------------------------------------

    def _wanted(self, of: Of, monitor_id: int, team_id: int | None) -> bool:
        return (
            (of.team is None or team_id == (None if of.team == "none" else of.team))
            and (of.teams is None or team_id in of.teams)
            and (of.monitors is None or monitor_id in of.monitors)
        )

    def _days(self, of: Of) -> list[Any]:
        return [d for d in self.days if self._wanted(of, d.monitor_id, d.team_id)]

    def _incidents(self, of: Of) -> list[tuple[int | None, Any]]:
        found = []
        kept: list[Any] = [*Incident.objects.all(), *IncidentSummary.objects.all()]
        for each in kept:
            periods = self.periods[each.monitor_id]
            begun = [p for p in periods if p.since <= each.opened_at]
            team = (begun[-1] if begun else periods[0]).team_id if periods else None
            overlaps = each.opened_at < self.end and (
                each.resolved_at is None or each.resolved_at > self.start
            )
            if overlaps and self._wanted(of, each.monitor_id, team):
                found.append((team, each))
        return found

    # --- the answers --------------------------------------------------------------

    def organization(self) -> Row:
        days = self._days(self.of)
        of_team = grouped(days, "team_id")
        listed = {team for team, _ in self._incidents(self.of)} | set(of_team)
        members = [added(rows) for rows in grouped(days, "monitor_id").values()]
        return {
            **self._mean_of(days),
            "low_monitors": sum(map(low, members)),
            "low_teams": sum(
                team not in of_team or low(added(of_team[team]))
                for team in listed - {None}
            ),
            "without_team": len({d.monitor_id for d in days if d.team_id is None}),
            "without_name": len({d.monitor_id for d in days} - set(self.names)),
        }

    def teams(self, limit: int, offset: int) -> tuple[int, list[Row]]:
        of_team = grouped(self._days(self.of), "team_id")
        listed = {team for team, _ in self._incidents(self.of)} | set(of_team)
        names = dict(Team.objects.values_list("pk", "name"))
        return page(
            [
                {"id": pk, "name": names.get(pk), **self._mean_of(of_team.get(pk, []))}
                for pk in listed
                if pk is not None
            ],
            limit,
            offset,
        )

    def monitors(self, limit: int, offset: int) -> tuple[int, list[Row]]:
        return page(
            [
                {
                    "id": pk,
                    "name": self.names.get(pk),
                    "deleted_at": self.deleted.get(pk),
                    "team": self._last_team(pk, {d.team_id for d in days}),
                    "maintenance_checks": 0,
                    **added(days),
                }
                for pk, days in grouped(self._days(self.of), "monitor_id").items()
            ],
            limit,
            offset,
        )

    def incidents(
        self, owner: Owner | Literal["0"], of: Of
    ) -> dict[int, dict[str, Row]]:
        apart: Any = defaultdict(lambda: defaultdict(list))
        for team, each in self._incidents(of):
            whose = {"0": 0, "team_id": team, "monitor_id": each.monitor_id}[owner]
            apart[whose][each.kind].append(each)
        return defaultdict(
            dict,
            {
                whose: {kind: self._ends(rows) for kind, rows in kinds.items()}
                for whose, kinds in apart.items()
            },
        )

    def stretches(self, owner: Owner, of: Of) -> dict[tuple[int, date], Row]:
        versions = (
            MonitorTargetVersion if owner == "monitor_id" else TeamTargetVersion
        ).objects.order_by("effective_from")
        dated = defaultdict(list)
        for version in versions:
            dated[getattr(version, owner)].append(version)
        apart = defaultdict(list)
        for day in self._days(of):
            whose = getattr(day, owner)
            begun = [v for v in dated[whose] if v.effective_from <= day.day]
            if begun and begun[-1].availability_target is not None:
                apart[whose, begun[-1].effective_from].append(day)
        found = {}
        for key, days in apart.items():
            members = grouped(days, "monitor_id")
            names = sorted(
                pk
                for pk, rows in members.items()
                if added(rows)["eligible_ms"] and low(added(rows))
            )
            found[key] = {
                **self._mean_of(days),
                "low_monitors": len(names),
                "low_named": names[:LOW_NAMED],
            }
        return found

    def maps(self, of: Of) -> list[Row]:
        counts: Counter[tuple[int, str, str]] = Counter()
        for day in self._days(of):
            for kind, shown in (
                ("bucket", day.latency_buckets),
                ("cause", day.error_counts),
            ):
                for key, count in shown.items():
                    counts[day.monitor_id, kind, key] += count
        return [
            {"monitor_id": pk, "kind": kind, "key": key, "count": count}
            for (pk, kind, key), count in counts.items()
        ]

    # --- what they are made of ------------------------------------------------------

    def _mean_of(self, days: list[Any]) -> Row:
        """Each monitor's shares, added up."""
        members = {pk: added(rows) for pk, rows in grouped(days, "monitor_id").items()}
        down = {
            pk: Fraction(row["down_ms"], row["judged_ms"])
            for pk, row in members.items()
            if row["judged_ms"]
        }
        slow = [
            Fraction(row["degraded_ms"], row["judged_ms"] - row["down_ms"])
            for row in members.values()
            if row["judged_ms"] > row["down_ms"]
        ]
        worst = min(down, key=lambda pk: (-down[pk], pk), default=None)
        return {
            **added(days),
            "monitors": len(members),
            "measured": len(down),
            "down_shares": sum(down.values()) if down else None,
            "measured_up": len(slow),
            "slow_shares": sum(slow) if slow else None,
            "worst": worst,
            "worst_down": None if worst is None else down[worst],
            "worst_name": None if worst is None else self.names.get(worst),
        }

    def _last_team(self, pk: int, teams: set[int | None]) -> int | None:
        until = min(filter(None, [self.end, self.deleted.get(pk)]))
        for period in reversed(self.periods[pk]):
            if period.since < until and period.team_id in teams:
                team: int | None = period.team_id
                return team
        return min(filter(None, teams), default=None)

    def _ends(self, rows: list[Any]) -> Row:
        ended = [i for i in rows if i.resolved_at and i.resolved_at <= self.end]
        recovered = [
            i
            for i in ended
            if (i.closed_reason or "recovered") == IncidentClosedReason.RECOVERED
        ]
        inside = [
            min(i.resolved_at or self.end, self.end) - max(i.opened_at, self.start)
            for i in rows
        ]
        return {
            "count": len(rows),
            "ended": len(ended),
            "recovered": len(recovered),
            "closed_by_deletion": sum(
                i.closed_reason == IncidentClosedReason.MONITOR_DELETED for i in ended
            ),
            "total_s": sum(each.total_seconds() for each in inside),
            "longest_s": max(inside).total_seconds(),
            "resolving_s": sum(
                (i.resolved_at - i.opened_at).total_seconds() for i in recovered
            ),
        }


def grouped(days: Iterable[Any], by: str) -> dict[Any, list[Any]]:
    found = defaultdict(list)
    for day in days:
        found[getattr(day, by)].append(day)
    return dict(found)


def added(days: list[Any]) -> Row:
    estimated = [d.day for d in days if d.time_estimated]
    return {
        **{name: sum(getattr(d, name) for d in days) for name in ADDED},
        "required": sum(d.eligible_ms * d.coverage_line for d in days),
        "estimated_on": max(estimated, default=None),
    }


def low(row: Row) -> bool:
    eligible: int = row["eligible_ms"]
    return eligible == 0 or row["judged_ms"] * 100 < row["required"]


def page(rows: list[Row], limit: int, offset: int) -> tuple[int, list[Row]]:
    rows.sort(key=lambda row: (row["name"] is None, row["name"] or "", row["id"]))
    return len(rows), rows[offset : offset + limit]
