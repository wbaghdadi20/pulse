"""The time of the hours v0.2.0 summed up that retention.roll_up() cannot measure: from
before the interval history, or without their raw checks (docs/adr/0065, part 2). It is
shared out by their counts, once, and marked. To be removed with the columns' nulls in
the release after the one that added them."""

from datetime import datetime, timedelta

from django.db import connection

from . import retention, timeline
from .models import CheckHour

# About 5 s for 500 monitors; three runs do the 91 days an upgrade finds.
PER_RUN = timedelta(days=31)

# An hour counts whole, as far as the monitor was monitored in it, shared by the checks
# of its row; an invalid check's share is unknown. A check at an interval over an hour
# also covers the hours without a row after it: up to the shortest interval in force in
# its hour, and to a deletion, so never more than was measured where this release did.
# CTEs after `rows`, the hourly rows to read, and timeline.ALIVE, up to `estimated`: the
# hours without a time, and those a check of a row covers after it, which can have a time
# already. The hourly job stores them (ESTIMATE), a read before it gives the same ones
# (uptime.TIME).
HOURS = f"""
    intervals AS (
        SELECT monitor_id, interval_s,
               CASE WHEN lag(starts) OVER by_start IS NULL
                    THEN '-infinity' ELSE starts END AS starts,
               coalesce(lead(starts) OVER by_start, 'infinity') AS ends
        FROM alive
        WINDOW by_start AS (PARTITION BY monitor_id ORDER BY starts, ends)
    ),
    runs AS (
        SELECT *, lag(run_ends) OVER (
                   PARTITION BY monitor_id ORDER BY run_starts, run_ends
               ) AS previous_ends
        FROM (
            SELECT monitor_id, min(starts) AS run_starts, counts_from, run_ends
            FROM alive
            GROUP BY monitor_id, counts_from, run_ends
        ) AS each_run
    ),
    stored AS (
        SELECT monitor_id, hour, checks, checks + invalid_checks AS made,
               maintenance_checks, failures - maintenance_failures AS down,
               degraded - maintenance_degraded AS slow, judged_ms,
               lead(hour) OVER (PARTITION BY monitor_id ORDER BY hour) AS next_hour
        FROM rows
        WHERE (SELECT waiting FROM to_estimate)
          AND (checks + invalid_checks > 0 OR judged_ms IS NULL)
    ),
    reaches AS (
        SELECT stored.monitor_id, stored.hour, stored.checks, stored.made,
               stored.maintenance_checks, stored.down, stored.slow, stored.judged_ms,
               least(
                   stored.hour + make_interval(
                       secs => greatest(
                           least(min(intervals.interval_s),
                                 min(folded_hours.shortest_interval_s)),
                           3600
                       )
                   ),
                   stored.next_hour
               ) AS ends
        FROM stored
        LEFT JOIN intervals
          ON intervals.monitor_id = stored.monitor_id
         AND intervals.starts < stored.hour + interval '1 hour'
         AND intervals.ends > stored.hour
        LEFT JOIN folded_hours
          ON folded_hours.monitor_id = stored.monitor_id
         AND folded_hours.hour = stored.hour
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, stored.next_hour
    ),
    spread AS (
        SELECT reaches.monitor_id, reaches.hour AS checked_hour, hours.hour,
               made, checks, maintenance_checks, down, slow
        FROM reaches
        CROSS JOIN LATERAL generate_series(
            reaches.hour, reaches.ends - interval '1 microsecond', interval '1 hour'
        ) AS hours (hour)
        WHERE reaches.judged_ms IS NULL OR hours.hour > reaches.hour
    ),
    in_force AS (
        SELECT spread.*,
               coalesce(sum({
    timeline.milliseconds(
        "least(runs.run_ends, spread.hour + interval '1 hour')"
        " - greatest(runs.counts_from, spread.hour)"
    )
}) FILTER (WHERE runs.monitor_id IS NOT NULL), 0)::bigint AS ms
        FROM spread
        LEFT JOIN runs
          ON runs.monitor_id = spread.monitor_id
         AND runs.counts_from < spread.hour + interval '1 hour'
         AND runs.run_ends > greatest(spread.hour, runs.counts_from)
         AND (spread.hour = spread.checked_hour
              OR runs.run_starts < spread.checked_hour + interval '1 hour'
                 AND coalesce(runs.previous_ends <= spread.checked_hour, true))
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
    ),
    estimated AS (
        SELECT monitor_id, hour, checked_hour,
               coalesce(ms * checks / nullif(made, 0), 0)
                   - coalesce(ms * maintenance_checks / nullif(made, 0), 0) AS judged_ms,
               coalesce(ms * down / nullif(made, 0), 0) AS down_ms,
               coalesce(ms * slow / nullif(made, 0), 0) AS degraded_ms,
               coalesce(ms * maintenance_checks / nullif(made, 0), 0) AS maintenance_ms
        FROM in_force
        WHERE hour = checked_hour OR ms > 0
    )"""

# Never past the roll-up's end (`until`): a row there would mark hours as summed up that
# are not. An hour of `stop` or later is only read for where the check before it ends.
ESTIMATE = f"""
    WITH picked AS (
        SELECT id, created_at FROM monitors
    ),
    cut AS (
        SELECT %(start)s::timestamptz - interval '2 days' AS periods_from
    ),
    {timeline.ALIVE},
    rows AS (
        SELECT * FROM check_hours
        WHERE hour >= (SELECT periods_from FROM cut)
          AND hour < %(stop)s::timestamptz + interval '1 day'
    ),
    to_estimate AS (SELECT true AS waiting),
    {HOURS}
    INSERT INTO check_hours (
        monitor_id, hour, checks, failures, latency_buckets,
        judged_ms, down_ms, degraded_ms, maintenance_ms, time_estimated
    )
    SELECT monitor_id, hour, 0, 0, '{{}}',
           judged_ms, down_ms, degraded_ms, maintenance_ms, true
    FROM estimated
    WHERE checked_hour < %(stop)s
    ON CONFLICT (monitor_id, hour) DO UPDATE
    SET judged_ms = EXCLUDED.judged_ms,
        down_ms = EXCLUDED.down_ms,
        degraded_ms = EXCLUDED.degraded_ms,
        maintenance_ms = EXCLUDED.maintenance_ms,
        time_estimated = true
    WHERE check_hours.judged_ms IS NULL
"""


def first_missing() -> datetime | None:
    """The oldest hour with a row that has no time yet."""
    return (
        CheckHour.objects.filter(judged_ms__isnull=True)
        .order_by("hour")
        .values_list("hour", flat=True)
        .first()
    )


def fill() -> int:
    """Estimate the oldest rows without their time, PER_RUN of hours at most. Returns
    the rows written. Run after retention.roll_up(), which measures those it can."""
    start = first_missing()
    until = retention.rolled_up_until()
    if start is None or until is None:
        return 0
    stop = start + PER_RUN
    # No slot of a check before `stop` reaches further.
    until = min(until, stop + timedelta(days=1))
    with connection.cursor() as cursor:
        cursor.execute(ESTIMATE, {"start": start, "stop": stop, "until": until})
        return int(cursor.rowcount)
