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
   No index starts with `checked_at`: a query over every monitor's checks of some time goes monitor by monitor, a
   `LATERAL ... OFFSET 0` (`retention.ROLL_UP`, `PRUNE`), or it reads the whole table (ADR 0024, amended 2026-12-26).
5. **Windows longer than the raw retention** read hourly sums from `check_hours` up to `rolled_up_until()` and raw
   checks after (`uptime.Window`, ADR 0024). Coverage (`uptime.COVERAGE`, ADR 0047) is one raw statement over the
   same split: the monitors' query from the ORM (`.query.sql_with_params()`) as its inner query, each monitor's
   raw checks in a `LATERAL ... OFFSET 0` over its `(monitor_id, checked_at)` range (without the fence Postgres pulls
   it into a join that scans every check), hours from `generate_series` and a running `max() OVER` of the newest
   hour with a check; one row per monitor and day comes back. The roll-up's boundary inside it is
   `retention.newest_hour()`, the queryset `rolled_up_until()` reads too: one definition, no extra query. Its CTEs are
   one composer, `uptime.judged_hours()` (`JUDGED_HOURS`, with a lifetime end for deleted monitors), shared with the
   daily figures (`monitors/daily.py`, `DAILY`, ADR 0055): a query that judges hours builds on it, never a copy.
   Only judged checks count: `Window.checks` and coverage leave `invalid` ones out (`outcome <> 'invalid'`, still
   answered from the index; an hourly row is a result only with `checks > 0`), the roll-ups count them in
   `invalid_checks` alone, and the breakdown reads `Window.every_check` to show them apart (ADR 0057).
   The reliability report (`monitors/reliability.py`) reads stored days from `check_days` and computes the others with
   `daily.figures`, never a third way: a day reads the same either way. Its queries are fixed in number whatever the
   monitors (`test_the_queries_do_not_grow_with_monitors`).
   The time each check stands for (`monitors/timeline.py`, ADR 0065) is one set of CTEs too, `ALIVE` and `MEASURED`
   over a `picked` and a `cut`: the roll-up stores it per hour, and a query that needs it live builds on them. An hourly
   row can have `checks = 0` (an earlier check stands for that hour): a count over hours adds up, it never counts rows.
6. **Idempotent upserts** use `INSERT ... ON CONFLICT (...) DO UPDATE` on a unique constraint (`retention.roll_up`);
   a row stored once and never changed uses `ON CONFLICT ON CONSTRAINT <name> DO NOTHING` (`daily.roll_up_days`).
7. **Many rows at once**: `core.db.delete_at_once(qs)` (one DELETE, database cascades, no signals), `QuerySet.update`
   with `F`/`Case` (no signals, no `save()`). Never `delete_at_once` on monitors.
8. **A foreign key already led by a composite index** gets `db_index=False` (`Check.monitor`, `TeamMember.team`).
9. **Lookups by slug or public id** only in `orgs/lookup.py` (`tests/orgs/test_lookup.py` fails on any other).

## Measuring

`make psql`, then `SET search_path` to the organization's schema and `EXPLAIN (ANALYZE, BUFFERS)` the query (README
"Database"). `make loadtest-compare BASE=main HEAD=HEAD` measures two commits; record the numbers in the ADR.
