"""The time each check stands for (docs/adr/0065, part 2), as CTEs that a statement
builds on. A check's slot runs from its start until the next check's start, or until
one interval and one grace later, or until monitoring stops, whichever comes first.

A statement gives `picked` (monitors: id, created_at), `cut` (one row: raw_from, the
top of the first hour read from raw checks; periods_from, LONGEST_SLOT before it) and
the parameter `until` (now, or the top of an hour), then uses:

- `alive`: the periods each monitor was monitored in, at which interval, right from
  periods_from on;
- `measured`: per monitor and clock hour, the milliseconds of its slots, by what the
  check found. No row: no check stands for any part of that hour;
- `monitored`: per monitor and clock hour or UTC day from the parameter `start`, the
  milliseconds it was monitored for and the checks that were due.

Times are cut to the millisecond first, so every sum is exact."""

from datetime import timedelta
from typing import Literal

from .models import MAX_INTERVAL_S, CheckOutcome

# How late a check can be on a healthy Pulse, the scheduler's tick, and at most half
# the interval: the first check of a monitor can come this long after its creation.
MAX_GRACE = timedelta(seconds=10)
# No check stands for more, so the newest check within it is all that an hour needs
# from before it.
LONGEST_SLOT = timedelta(seconds=MAX_INTERVAL_S) + MAX_GRACE

DEGRADED = CheckOutcome.DEGRADED.value
DOWN = CheckOutcome.DOWN.value
INVALID = CheckOutcome.INVALID.value


def grace(interval_s: str) -> str:
    return (
        f"least(interval '{MAX_GRACE.seconds} seconds',"
        f" make_interval(secs => {interval_s} / 2.0))"
    )


def milliseconds(interval: str) -> str:
    return f"(extract(epoch FROM {interval}) * 1000)::bigint"


# A monitor's first period starts at its creation: the history began later for the
# monitors that existed before it. Periods with the same counts_from are one run: the
# interval changed, monitoring went on. A run counts from one grace after its start,
# since no check can come sooner.
# Only the periods from the last one begun by periods_from are read (OFFSET 0: by the
# index, monitor by monitor). Those that began and ended inside one finished hour are
# not here but in folded_hours (monitors/folding.py).
ALIVE = """
    earliest AS MATERIALIZED (
        SELECT monitor_id, created_at, first_since, coalesce(
                   (SELECT max(since) FROM monitor_interval_periods
                    WHERE monitor_id = firsts.monitor_id
                      AND since <= (SELECT periods_from FROM cut)),
                   first_since
               ) AS since
        FROM (
            SELECT picked.id AS monitor_id, picked.created_at,
                   (SELECT min(since) FROM monitor_interval_periods
                    WHERE monitor_id = picked.id) AS first_since
            FROM picked
            OFFSET 0
        ) AS firsts
    ),
    alive AS (
        SELECT *, max(ends) OVER (PARTITION BY monitor_id, counts_from) AS run_ends
        FROM (
            SELECT periods.monitor_id, periods.interval_s,
                   date_trunc('milliseconds', CASE
                       WHEN periods.since = earliest.first_since
                       THEN least(periods.since, earliest.created_at)
                       ELSE periods.since
                   END) AS starts,
                   date_trunc('milliseconds', least(
                       coalesce(periods.until, 'infinity'), %(until)s::timestamptz
                   )) AS ends,
                   date_trunc('milliseconds', periods.counts_from) AS counts_from
            FROM earliest
            CROSS JOIN LATERAL (
                SELECT * FROM monitor_interval_periods
                WHERE monitor_id = earliest.monitor_id
                  AND since >= earliest.since
                  AND since < greatest(
                      %(until)s::timestamptz, earliest.since + interval '1 microsecond'
                  )
                OFFSET 0
            ) AS periods
        ) AS periods
        WHERE starts < %(until)s::timestamptz
    )"""

# Each monitor's checks are two ranges of (monitor_id, checked_at): the newest before
# raw_from, whose slot may reach past it, and all from there on. OFFSET 0 keeps
# Postgres from pulling the LATERAL up into a scan of the whole table. A check dated
# outside every period stands for nothing, and still ends the slot before it.
# in_period gives each check the last period begun by it: `nth` numbers a period and the
# checks after it alike, and max() finds the one row that has the period's values. Not a
# join: whatever its condition, Postgres can choose to compare every check of a monitor
# with every period, which took minutes for one with very many.
MEASURED = f"""
    seen AS (
        SELECT picked.id AS monitor_id, found.*
        FROM picked
        CROSS JOIN LATERAL (
            (SELECT id, checked_at, outcome, during_maintenance
             FROM checks
             WHERE monitor_id = picked.id
               AND checked_at < (SELECT raw_from FROM cut)
               AND checked_at >= (SELECT periods_from FROM cut)
             ORDER BY checked_at DESC, id DESC
             LIMIT 1)
            UNION ALL
            (SELECT id, checked_at, outcome, during_maintenance
             FROM checks
             WHERE monitor_id = picked.id
               AND checked_at >= (SELECT raw_from FROM cut)
               AND checked_at < %(until)s::timestamptz
             OFFSET 0)
        ) AS found
    ),
    in_order AS (
        SELECT monitor_id, outcome, during_maintenance,
               date_trunc('milliseconds', checked_at) AS started,
               lead(date_trunc('milliseconds', checked_at)) OVER (
                   PARTITION BY monitor_id ORDER BY checked_at, id
               ) AS next_started
        FROM seen
    ),
    in_period AS (
        SELECT monitor_id, started, next_started, outcome, during_maintenance,
               max(interval_s) OVER its_period AS interval_s,
               max(ends) OVER its_period AS ends,
               max(counts_from) OVER its_period AS counts_from,
               max(run_ends) OVER its_period AS run_ends
        FROM (
            SELECT *, count(ends) OVER (
                       PARTITION BY monitor_id
                       ORDER BY started, outcome IS NOT NULL, ends
                   ) AS nth
            FROM (
                SELECT monitor_id, started, next_started, outcome, during_maintenance,
                       NULL::int AS interval_s, NULL::timestamptz AS ends,
                       NULL::timestamptz AS counts_from, NULL::timestamptz AS run_ends
                FROM in_order
                UNION ALL
                SELECT monitor_id, starts, NULL, NULL, NULL,
                       interval_s, ends, counts_from, run_ends
                FROM alive
            ) AS checks_and_periods
        ) AS numbered
        WINDOW its_period AS (PARTITION BY monitor_id, nth)
    ),
    check_slots AS (
        SELECT monitor_id, outcome, during_maintenance,
               greatest(started, counts_from, (SELECT raw_from FROM cut)) AS starts,
               least(
                   next_started,
                   started + make_interval(secs => interval_s)
                       + {grace("interval_s")},
                   run_ends
               ) AS ends
        FROM in_period
        WHERE outcome IS NOT NULL AND started < ends
    ),
    pieces AS (
        SELECT check_slots.monitor_id, hours.hour, check_slots.outcome,
               check_slots.during_maintenance,
               {
    milliseconds(
        "least(check_slots.ends, hours.hour + interval '1 hour')"
        " - greatest(check_slots.starts, hours.hour)"
    )
} AS ms
        FROM check_slots
        CROSS JOIN LATERAL generate_series(
            date_trunc('hour', check_slots.starts, 'UTC'),
            check_slots.ends,
            interval '1 hour'
        ) AS hours (hour)
        WHERE check_slots.starts < check_slots.ends
          AND hours.hour < check_slots.ends
    ),
    measured AS (
        SELECT monitor_id, hour,
               coalesce(sum(ms) FILTER (WHERE during_maintenance), 0)::int
                   AS maintenance_ms,
               coalesce(sum(ms) FILTER (
                   WHERE NOT during_maintenance AND outcome <> '{INVALID}'
               ), 0)::int AS judged_ms,
               coalesce(sum(ms) FILTER (
                   WHERE NOT during_maintenance AND outcome = '{DEGRADED}'
               ), 0)::int AS degraded_ms,
               coalesce(sum(ms) FILTER (
                   WHERE NOT during_maintenance AND outcome = '{DOWN}'
               ), 0)::int AS down_ms
        FROM pieces
        GROUP BY 1, 2
    )"""


def monitored_ms(starts: str, ends: str) -> str:
    """The time monitored in a stretch of each period in `alive`, summed."""
    counted = milliseconds(f"{ends} - greatest({starts}, alive.counts_from)")
    return f"sum(greatest(0, {counted}))::bigint"


def checks_due(starts: str, ends: str) -> str:
    """The checks due in the same stretch, summed. Every period has its own grid of
    them, one interval apart from its start: the grid's points before the stretch's end
    less those before its start, so they add up however time is cut."""
    return f"sum({_due_before(ends)} - {_due_before(starts)})::int"


def _due_before(moment: str) -> str:
    interval_ms = "(alive.interval_s * 1000::bigint)"
    since = milliseconds(f"{moment} - alive.starts")
    return f"({since} + {interval_ms} - 1) / {interval_ms}"


def monitored(unit: Literal["hour", "day"]) -> str:
    """Rows of monitor and hour (its `starts`) or day it was alive in: at most two of
    each, the periods' and the folded hours'."""
    return f"""
    monitored AS (
        SELECT alive.monitor_id, units.starts,
               {monitored_ms("part.starts", "part.ends")} AS monitored_ms,
               {checks_due("part.starts", "part.ends")} AS checks_due
        FROM alive
        CROSS JOIN LATERAL generate_series(
            date_trunc(
                '{unit}', greatest(alive.starts, %(start)s::timestamptz), 'UTC'
            ),
            alive.ends,
            interval '1 {unit}'
        ) AS units (starts)
        CROSS JOIN LATERAL (
            SELECT greatest(
                       alive.starts, units.starts, %(start)s::timestamptz
                   ) AS starts,
                   least(alive.ends, units.starts + interval '1 {unit}') AS ends
        ) AS part
        WHERE part.starts < part.ends
        GROUP BY 1, 2
        UNION ALL
        SELECT folded.monitor_id, date_trunc('{unit}', folded.hour, 'UTC'),
               sum(folded.monitored_ms), sum(folded.checks_due)::int
        FROM picked
        CROSS JOIN LATERAL (
            SELECT * FROM folded_hours
            WHERE folded_hours.monitor_id = picked.id
              AND folded_hours.hour >= %(start)s::timestamptz
              AND folded_hours.hour < %(until)s::timestamptz
            OFFSET 0
        ) AS folded
        GROUP BY 1, 2
    )"""
