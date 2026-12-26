"""What keeps the cost of a read on the hours it covers, however often intervals changed
in them (docs/adr/0065, part 2): the periods that began and ended inside one finished
hour become one row of that hour. No figure moves: a reader cuts time at the top of an
hour, and an hour's time and checks due are sums over its periods."""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from django.db import OperationalError, connection, transaction

from core.db import lock_not_granted, time_out_lock_waits
from orgs.tenancy import current_organization

from . import estimates, retention, timeline

log = logging.getLogger(__name__)

# Periods looked at by one statement, a transaction of its own.
BATCH = 50_000
# For one organization and run: the others wait for it. The next run goes on.
TIME_BUDGET = timedelta(seconds=20)
clock: Callable[[], float] = time.monotonic
MAX_ID = 2**63 - 1

# Two in-hour periods stay: a monitor's first, which starts at its creation
# (timeline.ALIVE), and the one its newest check began in, whose slot can still reach
# into the hours not summed up. The latter is folded once a newer check is summed up.
FOLD = f"""
    WITH each_monitor AS (
        SELECT monitor_id,
               (SELECT min(since) FROM monitor_interval_periods AS periods
                WHERE periods.monitor_id = found.monitor_id) AS first_since,
               date_trunc('milliseconds', (
                   SELECT max(checked_at) FROM checks
                   WHERE checks.monitor_id = found.monitor_id
                     AND checked_at < %(until)s::timestamptz
               )) AS newest_check
        FROM (
            SELECT DISTINCT monitor_id FROM monitor_interval_periods
            WHERE id >= %(first)s AND id <= %(last)s
        ) AS found
    ),
    alive AS (
        DELETE FROM monitor_interval_periods AS periods
        USING each_monitor
        WHERE periods.monitor_id = each_monitor.monitor_id
          AND periods.id >= %(first)s AND periods.id <= %(last)s
          AND periods.until < %(until)s::timestamptz
          AND date_trunc('hour', periods.since, 'UTC')
              = date_trunc('hour', periods.until, 'UTC')
          AND periods.since > each_monitor.first_since
          AND (each_monitor.newest_check
               BETWEEN date_trunc('milliseconds', periods.since) AND periods.until
              ) IS NOT TRUE
        RETURNING periods.monitor_id, periods.interval_s,
                  date_trunc('milliseconds', periods.since) AS starts,
                  date_trunc('milliseconds', periods.until) AS ends,
                  date_trunc('milliseconds', periods.counts_from) AS counts_from
    ),
    folded AS (
        INSERT INTO folded_hours (
            monitor_id, hour, monitored_ms, checks_due, shortest_interval_s
        )
        SELECT monitor_id, date_trunc('hour', starts, 'UTC'),
               {timeline.monitored_ms("alive.starts", "alive.ends")},
               {timeline.checks_due("alive.starts", "alive.ends")},
               min(interval_s)
        FROM alive
        GROUP BY 1, 2
        ON CONFLICT (monitor_id, hour) DO UPDATE
        SET monitored_ms = folded_hours.monitored_ms + EXCLUDED.monitored_ms,
            checks_due = folded_hours.checks_due + EXCLUDED.checks_due,
            shortest_interval_s = least(
                folded_hours.shortest_interval_s, EXCLUDED.shortest_interval_s
            )
    )
    SELECT count(*) FROM alive
"""


def fold() -> int:
    """Fold every hour summed up, in batches until TIME_BUDGET is spent or a lock is not
    granted in time. Newest periods first: those that stay (FOLD) add up behind them, and
    never keep a run from the hours since the last one. Returns the periods folded. Run after
    rollup.hourly(): hours still without their time are measured and estimated from
    exact periods."""
    folded = 0
    last = MAX_ID
    stop_at = clock() + TIME_BUDGET.total_seconds()
    try:
        with _bounded_lock_waits():
            until = _end()
        if until is None:
            return 0
        while clock() < stop_at:
            with _bounded_lock_waits(), connection.cursor() as cursor:
                cursor.execute(
                    "SELECT min(id) FROM (SELECT id FROM monitor_interval_periods"
                    " WHERE id <= %s ORDER BY id DESC LIMIT %s) AS batch",
                    [last, BATCH],
                )
                ((first,),) = cursor.fetchall()
                if first is None:
                    return folded
                cursor.execute(FOLD, {"first": first, "last": last, "until": until})
                ((count,),) = cursor.fetchall()
            folded += count
            last = first - 1
    except OperationalError as exc:
        if not lock_not_granted(exc):
            raise
    org = current_organization()
    log.warning(
        "roll_up_checks: %s (%s) has more interval periods than one run looks at (%d "
        "folded, the newest first); the next run goes on",
        org.slug,
        org.public_id,
        folded,
    )
    return folded


def _end() -> datetime | None:
    until = retention.rolled_up_until()
    waiting = estimates.first_missing()
    return min(until, waiting) if until and waiting else until


@contextmanager
def _bounded_lock_waits() -> Iterator[None]:
    with transaction.atomic():
        time_out_lock_waits(
            connection, retention.ROLL_UP_LOCK_TIMEOUT_MS, transaction_only=True
        )
        yield
