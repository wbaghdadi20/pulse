# Queries and indexes

`checks` (one row per check: 8,640 a day for a 10 s monitor) and `check_hours` (one per monitor and hour) are the
large tables, in every organization's schema. Everything else is small.

1. **One read function per resource** (`monitors.services._monitors(caller)`): `select_related`, the newest check as
   one correlated subquery and the open incidents' kinds as an `ArraySubquery` (on the partial unique index of open
   incidents, for `state`, ADR 0047), so a list is one query (ADR 0012). Add what a serializer needs there, not in the
   serializer, and pin the count with `django_assert_num_queries`.
2. **Services return lazy querysets**; the paginator adds `LIMIT`. Large or growing lists offer keyset pages
   (`core.pagination.AfterIdPagination`, ADR 0011; a log read newest first, `BeforeIdPagination`).
3. **Counts name a non-null column** (`Count("*")`, `Count("outcome", filter=DOWN)`), so the covering index answers
   without visiting the table (`monitors/uptime.py` `aggregates`).
4. **The covering index** `checks_monitor_checked_outcome` on `(monitor, checked_at)` includes `outcome`, `latency_ms`
   and `during_maintenance` (ADRs 0022, 0037). A query over a window that reads another column of `checks` visits the
   heap: measure it (ADR 0038's amendment has the numbers and the signal to widen the index).
5. **Windows longer than the raw retention** read hourly sums from `check_hours` up to `rolled_up_until()` and raw
   checks after (`uptime.Window`, ADR 0024). Uptime and coverage are shares of time (`uptime.time_statement`,
   ADR 0065, part 2), one raw statement over the same split: the monitors' query from the ORM
   (`.query.sql_with_params()`) as `picked`, `check_hours`' stored milliseconds, each monitor's raw checks in a
   `LATERAL ... OFFSET 0` over its `(monitor_id, checked_at)` range (without the fence Postgres pulls it into a join
   that scans every check), and the monitored time from the interval periods. The roll-up's boundary inside it is
   `retention.newest_hour()`, the queryset `rolled_up_until()` reads too: one definition, no extra query. The daily
   figures (`monitors/daily.py`, `DAILY`, ADR 0055) build on the same statement: a query that needs time does too,
   never a copy. Every window starts at the top of an hour (`uptime.start_of_window`).
   Only judged checks count: `Window.checks` leaves `invalid` ones out (`outcome <> 'invalid'`, still
   answered from the index; an hourly row is a result only with `checks > 0`), the roll-ups count them in
   `invalid_checks` alone, and the breakdown reads `Window.every_check` to show them apart (ADR 0057).
   The reliability report (`monitors/report_sums.py`) reads stored days from `check_days` and computes the others with
   `daily.statement`, never a third way: a day reads the same either way. Postgres makes every sum, and Python holds one
   page: never read a row per monitor there. Its queries are fixed in number whatever the monitors
   (`test_the_queries_do_not_grow_with_monitors`). Give `daily.statement` ids, never a subquery: a wrong guess of how
   many monitors there are turned its joins into nested loops, 55 s for 2.
   For many monitors `uptime.time_in_all` (one row each), never `uptime.time_per_day` (one for each day of each): 90 days
   of 10,000 are 910,000 rows in a process of 512 MB.
   `check_hours` lies on disk hour by hour, so reading many monitors' months of it one monitor at a time is nearly a page
   for each row: seconds in memory, half a minute from disk for 1,000 monitors. Finished days are in `check_days`: the
   status page reads them there and only the hours around them (`monitors/status_figures.py`, ADR 0009).
   The time each check stands for (`monitors/timeline.py`, ADR 0065) is one set of CTEs, `ALIVE` and `MEASURED`
   over a `picked` and a `cut`: the roll-up stores it per hour, and a query that needs it live builds on them. An hourly
   row can have `checks = 0` (an earlier check stands for that hour): a count over hours adds up, it never counts rows.
   A check meets its interval period in one sorted pass, never a join: whatever the condition, Postgres can compare
   every check with every period when it expects few. The periods inside an hour summed up are folded into
   `folded_hours` (`monitors/folding.py`): time or checks due read from `monitor_interval_periods` alone miss them.
   While an hour from v0.2.0 waits for its time, the read adds `estimates.HOURS`: one pass over hours, no join either.
6. **Idempotent upserts** use `INSERT ... ON CONFLICT (...) DO UPDATE` on a unique constraint (`retention.roll_up`);
   a row stored once and never changed uses `ON CONFLICT ON CONSTRAINT <name> DO NOTHING` (`daily.roll_up_days`).
7. **Many rows at once**: `core.db.delete_at_once(qs)` (one DELETE, database cascades, no signals), `QuerySet.update`
   with `F`/`Case` (no signals, no `save()`). Never `delete_at_once` on monitors. Rows whose number has no bound, from a task: `core.db.delete_in_parts(qs)`.
8. **A foreign key already led by a composite index** gets `db_index=False` (`Check.monitor`, `TeamMember.team`).
9. **Lookups by slug or public id** only in `orgs/lookup.py` (`tests/orgs/test_lookup.py` fails on any other).

## Measuring

Postgres's JIT is off on every connection (`config/settings.py`, ADR 0065): `SET jit = off` first in psql, or a plan
shows seconds of compiling that Pulse never pays.

`make psql`, then `SET search_path` to the organization's schema and `EXPLAIN (ANALYZE, BUFFERS)` the query (README
"Database"). `make loadtest-compare BASE=main HEAD=HEAD` measures two commits; record the numbers in the ADR.
