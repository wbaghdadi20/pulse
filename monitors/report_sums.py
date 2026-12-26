"""The sums the reliability report shows (docs/adr/0055), added up by Postgres: over
the organization, over a page of teams or a page of monitors, and over each stretch
of days with one target. A request holds one page of them, however many monitors and
teams there are (docs/adr/0065, part 5)."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal

from django.db import connection
from django.db.models import Q

from . import daily, uptime
from .errors import DaysNotStoredYet
from .models import IncidentClosedReason, MonitorTeamPeriod

# Days of a period computed in the request at most: today, yesterday until the
# roll-up stores it, and one missed run.
LIVE_DAYS = 3
# The ids a team's stretch names of its monitors observed too little: with twenty, the
# largest page of teams would pass 2,000,000 bytes (docs/adr/0065, part 5).
LOW_NAMED = 10
# What Postgres takes as an OFFSET.
LARGEST_OFFSET = 2**63 - 1

COUNTS = [
    "checks",
    "failures",
    "maintenance_checks",
    "maintenance_failures",
    "invalid_checks",
]

type TeamFilter = int | Literal["none"] | None
type Owner = Literal["team_id", "monitor_id"]
type Row = dict[str, Any]
type Bound = tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class Of:
    """Whose days and incidents: in one team or in none (`team`), in some teams, of
    some monitors."""

    team: TeamFilter = None
    teams: list[int] | None = None
    monitors: list[int] | None = None

    def sql(self) -> Bound:
        """Conditions on monitor_id and team_id."""
        wanted = "true"
        params: dict[str, Any] = {}
        if self.team == "none":
            wanted += " AND team_id IS NULL"
        elif self.team is not None:
            wanted += " AND team_id = %(of_team)s"
            params["of_team"] = self.team
        if self.teams is not None:
            wanted += " AND team_id = ANY(%(of_teams)s)"
            params["of_teams"] = self.teams
        if self.monitors is not None:
            wanted += " AND monitor_id = ANY(%(of_monitors)s)"
            params["of_monitors"] = self.monitors
        return wanted, params

    def only(self, owner: Owner, ids: list[int]) -> Of:
        if owner == "team_id":
            return replace(self, teams=ids)
        return replace(self, monitors=ids)


# --- sums ------------------------------------------------------------------------

ADDED = ", ".join(f"sum({name}) AS {name}" for name in [*COUNTS, *uptime.TIME_FIELDS])
OF_DAYS = f"""
    {ADDED},
    sum(eligible_ms::bigint * coverage_line) AS required,
    max(day) FILTER (WHERE time_estimated) AS estimated_on
"""
OF_SUMS = f"{ADDED}, sum(required) AS required, max(estimated_on) AS estimated_on"
LOW = "(eligible_ms = 0 OR judged_ms * 100 < required)"

# One monitor's shares, to 50 decimals, and their sum to 40. Every line a mean is
# compared with or rounded to has 9 decimals at most, so a mean exactly on one stays
# on it: three times a third down is exactly one.
DOWN = "down_ms::numeric(70, 50) / nullif(judged_ms, 0)"
SLOW = "degraded_ms::numeric(70, 50) / nullif(judged_ms - down_ms, 0)"
OVER_MONITORS = f"""
    count(*) AS monitors,
    count({DOWN}) AS measured, round(sum({DOWN}), 40) AS down_shares,
    count({SLOW}) AS measured_up, round(sum({SLOW}), 40) AS slow_shares,
    {OF_SUMS}
"""
WORST = f"""
    max({DOWN}) AS worst_down,
    (array_agg(monitor_id ORDER BY {DOWN} DESC, monitor_id)
     FILTER (WHERE judged_ms > 0))[1] AS worst
"""

# Of every monitor, a purged one included.
KEPT = """(
            SELECT monitor_id, kind, opened_at, resolved_at, closed_reason
            FROM incidents
            UNION ALL
            SELECT monitor_id, kind, opened_at, resolved_at, closed_reason
            FROM incident_summaries
        ) AS i"""
OVERLAPPING = """i.opened_at < %(period_end)s
          AND (i.resolved_at IS NULL OR i.resolved_at > %(period_start)s)"""
# Each incident overlapping the period, with the team its monitor was in when it opened:
# the newest period started by then, else the monitor's first (a monitor's first period
# starts a moment after its creation).
INCIDENTS = f"""
    SELECT * FROM (
        SELECT i.*, period.team_id
        FROM {KEPT}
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
        WHERE {OVERLAPPING}
    ) AS overlapping
    WHERE {{wanted}}
"""
# Without the team: finding it takes a hundred times longer than reading the rest.
INCIDENTS_OF_ANY_TEAM = f"SELECT * FROM {KEPT} WHERE {OVERLAPPING} AND {{wanted}}"

WORST_NAME = "(SELECT name FROM monitors WHERE id = sums.worst) AS worst_name"

PARTS = f"""
    WITH days AS ({{days}}),
    parts AS (
        SELECT monitor_id, team_id, {OF_DAYS} FROM days GROUP BY 1, 2
    )
"""

ORGANIZATION = f"""
    {PARTS},
    whole AS (SELECT monitor_id, {OF_SUMS} FROM parts GROUP BY 1),
    of_team AS (
        SELECT team_id, {OF_SUMS} FROM parts WHERE team_id IS NOT NULL GROUP BY 1
    ),
    with_incidents AS (
        SELECT DISTINCT team_id FROM ({{incidents}}) AS spans WHERE team_id IS NOT NULL
    )
    SELECT sums.*, {WORST_NAME},
           (SELECT count(*) FROM of_team WHERE {LOW}) + (
               SELECT count(*) FROM with_incidents
               WHERE team_id NOT IN (SELECT team_id FROM of_team)
           ) AS low_teams,
           (SELECT count(*) FROM parts WHERE team_id IS NULL) AS without_team
    FROM (
        SELECT {OVER_MONITORS}, {WORST},
               count(*) FILTER (WHERE {LOW}) AS low_monitors,
               count(*) FILTER (
                   WHERE monitor_id NOT IN (SELECT id FROM monitors)
               ) AS without_name
        FROM whole
    ) AS sums
"""

# The count is read even where the page is empty.
PAGED = """
    SELECT counted.total, page.*
    FROM (SELECT count(*) AS total FROM {all}) AS counted
    LEFT JOIN ({page}) AS page ON true
    ORDER BY page.name COLLATE "C" NULLS LAST, page.id
"""
PAGE = 'ORDER BY name COLLATE "C" NULLS LAST, id LIMIT %(limit)s OFFSET %(offset)s'

# A team is listed for an incident opened in it too, though it has no monitor's day.
TEAMS = f"""
    {PARTS},
    listed AS (
        SELECT team_id FROM parts WHERE team_id IS NOT NULL
        UNION
        SELECT team_id FROM ({{incidents}}) AS spans WHERE team_id IS NOT NULL
    )
    {
    PAGED.format(
        all="listed",
        page=f'''
        SELECT page.*, sums.*, {WORST_NAME}
        FROM (
            SELECT listed.team_id AS id, teams.name
            FROM listed LEFT JOIN teams ON teams.id = listed.team_id
            {PAGE}
        ) AS page
        LEFT JOIN LATERAL (
            SELECT {OVER_MONITORS}, {WORST} FROM parts WHERE team_id = page.id
        ) AS sums ON true
    ''',
    )
}
"""

# The page of every monitor's days, chosen before any is computed.
LISTED = f"""
    WITH whole AS (
        SELECT DISTINCT monitor_id AS id FROM check_days
        WHERE day BETWEEN %(first)s AND %(stored_to)s
        {{live}}
    )
    {
    PAGED.format(
        all="whole",
        page=f'''
        SELECT whole.id, monitors.name
        FROM whole LEFT JOIN monitors ON monitors.id = whole.id
        {PAGE}
    ''',
    )
}
"""

# The team: of those the monitor has rows for, the one it was in last. By the index,
# newest first, until a period in one of them: each hour's rows go to the team it
# began in, so within the last hour or so of the period.
MONITORS = f"""
    {PARTS},
    whole AS (
        SELECT monitor_id, count(*) AS teams, min(team_id) AS a_team,
               array_agg(coalesce(team_id, 0)) AS team_keys, {OF_SUMS}
        FROM parts GROUP BY 1
    )
    {
    PAGED.format(
        all="whole",
        page=f'''
        SELECT page.*, whole.*, coalesce(nullif(last_team.key, 0), CASE
                   WHEN last_team.key IS NULL THEN whole.a_team
               END) AS team
        FROM (
            SELECT whole.monitor_id AS id, monitors.name,
                   coalesce(monitors.deleted_at, purged.deleted_at) AS deleted_at
            FROM whole
            LEFT JOIN monitors ON monitors.id = whole.monitor_id
            LEFT JOIN purged_monitors AS purged ON purged.id = whole.monitor_id
            {PAGE}
        ) AS page
        JOIN whole ON whole.monitor_id = page.id
        LEFT JOIN LATERAL (
            SELECT coalesce(team_id, 0) AS key FROM monitor_team_periods
            WHERE whole.teams > 1 AND monitor_id = whole.monitor_id
              AND since < least(%(period_end)s, page.deleted_at)
              AND coalesce(team_id, 0) = ANY (whole.team_keys)
            ORDER BY since DESC, id DESC LIMIT 1
        ) AS last_team ON true
    ''',
    )
}
"""

# Each day belongs to its owner's newest version by then (target_history).
STRETCHES = f"""
    SELECT owner, since, {OVER_MONITORS},
           count(*) FILTER (WHERE eligible_ms > 0 AND {LOW}) AS low_monitors,
           (array_agg(monitor_id ORDER BY monitor_id)
            FILTER (WHERE eligible_ms > 0 AND {LOW}))[1:{LOW_NAMED}] AS low_named
    FROM (
        SELECT days.{{owner}} AS owner, version.effective_from AS since, monitor_id,
               {OF_DAYS}
        FROM ({{days}}) AS days
        CROSS JOIN LATERAL (
            SELECT effective_from, availability_target FROM {{versions}}
            WHERE {{owner}} = days.{{owner}} AND effective_from <= days.day
            ORDER BY effective_from DESC LIMIT 1
        ) AS version
        WHERE version.availability_target IS NOT NULL
        GROUP BY 1, 2, 3
    ) AS members
    GROUP BY 1, 2
"""

MAPS = """
    SELECT days.monitor_id, kinds.kind, entry.key, sum(entry.value::int) AS count
    FROM ({days}) AS days
    CROSS JOIN LATERAL (VALUES
        ('bucket', days.latency_buckets),
        ('cause', days.error_counts)
    ) AS kinds (kind, counts)
    CROSS JOIN LATERAL jsonb_each_text(kinds.counts) AS entry
    GROUP BY 1, 2, 3
"""

# Per kind: those overlapping the period, their time inside it, and how the ones that
# ended in it ended.
INCIDENT_SUMS = f"""
    SELECT {{owner}} AS owner, kind, count(*) AS count,
           count(*) FILTER (WHERE ended) AS ended,
           count(*) FILTER (WHERE ended AND recovered) AS recovered,
           count(*) FILTER (
               WHERE ended AND closed_reason = '{IncidentClosedReason.MONITOR_DELETED}'
           ) AS closed_by_deletion,
           extract(epoch FROM sum(inside)) AS total_s,
           extract(epoch FROM max(inside)) AS longest_s,
           extract(epoch FROM sum(resolved_at - opened_at)
               FILTER (WHERE ended AND recovered)) AS resolving_s
    FROM (
        SELECT *,
               least(resolved_at, %(period_end)s)
                   - greatest(opened_at, %(period_start)s) AS inside,
               coalesce(resolved_at <= %(period_end)s, false) AS ended,
               coalesce(nullif(closed_reason, ''), '{IncidentClosedReason.RECOVERED}')
                   = '{IncidentClosedReason.RECOVERED}' AS recovered
        FROM ({{incidents}}) AS spans
    ) AS spans
    GROUP BY 1, 2
"""


VERSIONS: dict[Owner, str] = {
    "team_id": "team_target_versions",
    "monitor_id": "monitor_target_versions",
}


# --- reading them ----------------------------------------------------------------


class Sums:
    """Of the days from `first` to `last`, the part `team` asks for. A day rolled up
    is read from check_days, any other computed by the statement that rolls it up."""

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
        self._last, self._now = last, now
        newest = daily.rolled_until()
        stored_to = min(last, newest) if newest else first - daily.DAY
        live_from = daily.first_day_alive(max(first, stored_to + daily.DAY))
        self._live_from = live_from if live_from and live_from <= last else None
        if self._live_from and (last - self._live_from).days >= LIVE_DAYS:
            raise DaysNotStoredYet
        self._period = {
            "first": first,
            "stored_to": stored_to,
            "period_start": start,
            "period_end": end,
        }

    def organization(self) -> Row:
        (found,) = self._over_days(ORGANIZATION, self.of)
        return found

    def teams(self, limit: int, offset: int) -> tuple[int, list[Row]]:
        return self._page(TEAMS, self.of, limit, offset)

    def monitors(self, limit: int, offset: int) -> tuple[int, list[Row]]:
        if self.of.team is not None:
            return self._page(MONITORS, self.of, limit, offset)
        total, ids = self._listed(limit, offset)
        if not ids:
            return total, []
        return total, self._page(MONITORS, self.of.only("monitor_id", ids), limit, 0)[1]

    def incidents(
        self, owner: Owner | Literal["0"], of: Of
    ) -> dict[int, dict[str, Row]]:
        """Per team, per monitor or in all (0), and kind."""
        wanted, params = of.sql()
        found: defaultdict[int, dict[str, Row]] = defaultdict(dict)
        by_team = owner == "team_id" or "team_id" in wanted
        incidents = INCIDENTS if by_team else INCIDENTS_OF_ANY_TEAM
        for row in self._rows(
            INCIDENT_SUMS.format(
                owner=owner, incidents=incidents.format(wanted=wanted)
            ),
            params,
        ):
            found[row["owner"]][row["kind"]] = row
        return found

    def stretches(self, owner: Owner, of: Of) -> dict[tuple[int, date], Row]:
        """Per team or monitor and first day of a version with a target, the sums of
        the days it applies to."""
        rows = self._over_days(STRETCHES, of, owner=owner, versions=VERSIONS[owner])
        return {(row["owner"], row["since"]): row for row in rows}

    def maps(self, of: Of) -> list[Row]:
        """Latency buckets and causes, per monitor."""
        return self._over_days(MAPS, of)

    def _page(
        self, statement: str, of: Of, limit: int, offset: int
    ) -> tuple[int, list[Row]]:
        page = {"limit": limit, "offset": min(offset, LARGEST_OFFSET)}
        rows = self._over_days(statement, of, page)
        return rows[0]["total"], [row for row in rows if row["id"] is not None]

    def _listed(self, limit: int, offset: int) -> tuple[int, list[int]]:
        page: Row = {"limit": limit, "offset": min(offset, LARGEST_OFFSET)}
        live = ""
        if self._live_from is not None:
            found, params = daily.with_a_row(self._live_from, self._last, self._now)
            live, page = f"UNION ({found})", params | page
        rows = self._rows(LISTED.format(live=live), page)
        return rows[0]["total"], [row["id"] for row in rows if row["id"] is not None]

    def _over_days(
        self, statement: str, of: Of, more: Row | None = None, **names: str
    ) -> list[Row]:
        wanted, params = of.sql()
        days, of_days = self._day_rows(of)
        incidents = INCIDENTS.format(wanted=wanted)
        return self._rows(
            statement.format(days=days, incidents=incidents, **names),
            params | of_days | (more or {}),
        )

    def _rows(self, sql: str, params: Row) -> list[Row]:
        with connection.cursor() as cursor:
            cursor.execute(sql, self._period | params)
            columns = [column.name for column in cursor.description or ()]
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def _day_rows(self, of: Of) -> Bound:
        """One row per monitor, day and team, with check_days' columns."""
        wanted, _ = of.sql()
        sql = (
            f"SELECT {daily.COLUMNS} FROM check_days"
            f" WHERE day BETWEEN %(first)s AND %(stored_to)s AND {wanted}"
        )
        if self._live_from is None:
            return sql, {}
        some = self._some_alive(of, self._live_from)
        if some == []:
            return sql, {}
        live, params = daily.statement(self._live_from, self._last, self._now, some)
        return (
            f"{sql} UNION ALL SELECT {daily.COLUMNS}"
            f" FROM ({live}) AS live ({daily.COLUMNS}) WHERE {wanted}",
            params,
        )

    def _some_alive(self, of: Of, live_from: date) -> list[int] | None:
        """The monitors that can have a day of `of` since `live_from`, None for all of
        them: the days of any other would be computed only to be left out. By id: of
        a subquery Postgres guesses the size, and it took 55 s, not 2, for 2,000
        monitors it guessed to be one. By their open periods, one each: a monitor that
        left a team since `live_from` began its own since."""
        if of.monitors is not None:
            return of.monitors
        teams = [*(of.teams or []), *([of.team] if isinstance(of.team, int) else [])]
        if not teams:
            return None
        found = MonitorTeamPeriod.objects.filter(
            Q(team_id__in=teams) | Q(since__gte=daily.start_of(live_from)),
            until__isnull=True,
        ).values_list("monitor_id", flat=True)
        return list(found)
