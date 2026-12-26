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
# CTEs after FIRST_READ, `rows`, the hourly rows from there on, and timeline.ALIVE, up to `estimated`: the
# hours without a time, and those a check of a row covers after it, which can have a time
# already. The hourly job stores them (ESTIMATE), a read before it gives the same ones
# (uptime.TIME). `waiting`: first_missing(); no check from before REACH covers its hour.
# Periods and runs are cut into hours and added up with the rows, never joined to them,
# so the cost is their sum (as timeline.MEASURED).
REACH = "interval '2 days'"
FIRST_READ = f"""
    first_read AS (
        SELECT greatest(
                   periods_from, %(waiting)s::timestamptz - {REACH}
               ) AS hour
        FROM cut
    )"""
HOURS = f"""
    stored AS (
        SELECT monitor_id, hour, checks, checks + invalid_checks AS made,
               maintenance_checks, failures - maintenance_failures AS down,
               degraded - maintenance_degraded AS slow, judged_ms,
               lead(hour) OVER (PARTITION BY monitor_id ORDER BY hour) AS next_hour
        FROM rows
        WHERE checks + invalid_checks > 0 OR judged_ms IS NULL
    ),
    intervals AS (
        SELECT monitor_id, interval_s, starts, ends,
               date_trunc('hour', starts, 'UTC') AS hour
        FROM (
            SELECT monitor_id, interval_s,
                   CASE WHEN lag(starts) OVER by_start IS NULL
                        THEN '-infinity' ELSE starts END AS starts,
                   coalesce(lead(starts) OVER by_start, 'infinity') AS ends
            FROM alive
            WINDOW by_start AS (PARTITION BY monitor_id ORDER BY starts, ends)
        ) AS periods
    ),
    runs AS (
        SELECT monitor_id, min(starts) AS run_starts, counts_from, run_ends
        FROM alive
        GROUP BY monitor_id, counts_from, run_ends
    ),
    each_hour AS (
        SELECT monitor_id, hour, max(checks) AS checks, max(made) AS made,
               max(maintenance_checks) AS maintenance_checks, max(down) AS down,
               max(slow) AS slow, max(judged_ms) AS judged_ms,
               max(next_hour) AS next_hour, min(shortest_s) AS shortest_s,
               bool_or(from_the_top) AS from_the_top, max(last_s) AS last_s,
               max(ms) AS ms, min(run_ends) AS run_ends, min(counts_from) AS counts_from
        FROM (
            SELECT monitor_id, hour, checks, made, maintenance_checks, down, slow,
                   judged_ms, next_hour, NULL::int AS shortest_s,
                   NULL::boolean AS from_the_top, NULL::int AS last_s,
                   NULL::bigint AS ms, NULL::timestamptz AS run_ends,
                   NULL::timestamptz AS counts_from
            FROM stored
            UNION ALL
            SELECT monitor_id, hour, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
                   min(interval_s) FILTER (WHERE ends > hour), bool_or(starts = hour),
                   (array_agg(interval_s ORDER BY starts DESC, ends DESC))[1],
                   NULL, NULL, NULL
            FROM intervals
            GROUP BY 1, 2
            UNION ALL
            SELECT folded.monitor_id, folded.hour, NULL, NULL, NULL, NULL, NULL, NULL,
                   NULL, folded.shortest_interval_s, NULL, NULL, NULL, NULL, NULL
            FROM picked
            CROSS JOIN LATERAL (
                SELECT * FROM folded_hours
                WHERE folded_hours.monitor_id = picked.id
                  AND folded_hours.hour >= (SELECT hour FROM first_read)
                  AND folded_hours.hour < %(until)s::timestamptz
                OFFSET 0
            ) AS folded
            UNION ALL
            SELECT runs.monitor_id, hours.hour, NULL, NULL, NULL, NULL, NULL, NULL,
                   NULL, NULL, NULL, NULL,
                   sum(greatest(0, {
    timeline.milliseconds(
        "least(runs.run_ends, hours.hour + interval '1 hour')"
        " - greatest(runs.counts_from, hours.hour)"
    )
}))::bigint, min(runs.run_ends), min(runs.counts_from)
            FROM runs
            CROSS JOIN LATERAL generate_series(
                date_trunc('hour', greatest(
                    runs.run_starts, (SELECT hour FROM first_read)
                ), 'UTC'),
                runs.run_ends - interval '1 microsecond',
                interval '1 hour'
            ) AS hours (hour)
            GROUP BY 1, 2
        ) AS parts
        GROUP BY 1, 2
    ),
    reaches AS (
        SELECT *, least(
                   hour + make_interval(secs => greatest(
                       least(shortest_s,
                             CASE WHEN from_the_top IS NOT TRUE THEN before_s END),
                       3600
                   )),
                   next_hour,
                   run_ends
               ) AS ends
        FROM (
            SELECT *, lag(newest_s) OVER (
                       PARTITION BY monitor_id ORDER BY hour
                   ) AS before_s
            FROM (
                SELECT *, max(last_s) OVER (PARTITION BY monitor_id, nth) AS newest_s
                FROM (
                    SELECT *, count(last_s) OVER (
                               PARTITION BY monitor_id ORDER BY hour
                           ) AS nth
                    FROM each_hour
                ) AS numbered
            ) AS in_force
        ) AS in_order
        WHERE made IS NOT NULL
    ),
    spread AS (
        SELECT monitor_id, hour AS checked_hour, hour, made, checks,
               maintenance_checks, down, slow, coalesce(ms, 0) AS ms
        FROM reaches
        WHERE judged_ms IS NULL
        UNION ALL
        SELECT monitor_id, reaches.hour, hours.hour, made, checks,
               maintenance_checks, down, slow, {
    timeline.milliseconds(
        "least(reaches.run_ends, hours.hour + interval '1 hour')"
        " - greatest(reaches.counts_from, hours.hour)"
    )
}
        FROM reaches
        CROSS JOIN LATERAL generate_series(
            reaches.hour + interval '1 hour',
            reaches.ends - interval '1 microsecond',
            interval '1 hour'
        ) AS hours (hour)
        WHERE reaches.run_ends IS NOT NULL
    ),
    estimated AS (
        SELECT monitor_id, hour, checked_hour,
               coalesce(ms * checks / nullif(made, 0), 0)
                   - coalesce(ms * maintenance_checks / nullif(made, 0), 0) AS judged_ms,
               coalesce(ms * down / nullif(made, 0), 0) AS down_ms,
               coalesce(ms * slow / nullif(made, 0), 0) AS degraded_ms,
               coalesce(ms * maintenance_checks / nullif(made, 0), 0) AS maintenance_ms
        FROM spread
        WHERE hour = checked_hour OR ms > 0
    )"""

# Never past the roll-up's end (`until`): a row there would mark hours as summed up that
# are not. An hour of `stop` or later is only read for where the check before it ends.
ESTIMATE = f"""
    WITH picked AS (
        SELECT id, created_at FROM monitors
    ),
    cut AS (
        SELECT %(waiting)s::timestamptz - {REACH} AS periods_from
    ),
    {timeline.ALIVE},
    {FIRST_READ},
    rows AS (
        SELECT * FROM check_hours
        WHERE hour >= (SELECT hour FROM first_read)
          AND hour < %(stop)s::timestamptz + interval '1 day'
    ),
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
    """The oldest hour with a row that has no time yet. One look into an index of
    those rows alone."""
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
        cursor.execute(ESTIMATE, {"waiting": start, "stop": stop, "until": until})
        return int(cursor.rowcount)
