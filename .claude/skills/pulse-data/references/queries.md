# Queries and indexes

`checks` (one row per check: 8,640 a day for a 10 s monitor) and `check_hours` (one per monitor and hour) are the
large tables, in every organization's schema. Everything else is small.

1. **One read function per resource** (`monitors.services._monitors(caller)`): `select_related`, the newest check as
   one correlated subquery and the open incidents' kinds as an `ArraySubquery` (on the partial unique index of open
   incidents, for `state`, ADR 0047), so a list is one query (ADR 0012). Add what a serializer needs there, not in the
   serializer, and pin the count with `django_assert_num_queries`.
2. **Services return lazy querysets**; the paginator adds `LIMIT`. Large or growing lists offer keyset pages
   (`core.pagination.AfterIdPagination`, ADR 0011).
3. **Counts name a non-null column** (`Count("*")`, `Count("outcome", filter=DOWN)`), so the covering index answers
   without visiting the table (`monitors/uptime.py` `aggregates`).
4. **The covering index** `checks_monitor_checked_outcome` on `(monitor, checked_at)` includes `outcome`, `latency_ms`
   and `during_maintenance` (ADRs 0022, 0037). A query over a window that reads another column of `checks` visits the
   heap: measure it (ADR 0038's amendment has the numbers and the signal to widen the index).
5. **Windows longer than the raw retention** read hourly sums from `check_hours` up to `rolled_up_until()` and raw
   checks after (`uptime.Window`, ADR 0024).
6. **Idempotent upserts** use `INSERT ... ON CONFLICT (...) DO UPDATE` on a unique constraint (`retention.hourly`).
7. **Many rows at once**: `core.db.delete_at_once(qs)` (one DELETE, database cascades, no signals), `QuerySet.update`
   with `F`/`Case` (no signals, no `save()`). Never `delete_at_once` on monitors.
8. **A foreign key already led by a composite index** gets `db_index=False` (`Check.monitor`, `TeamMember.team`).
9. **Lookups by slug or public id** only in `orgs/lookup.py` (`tests/orgs/test_lookup.py` fails on any other).

## Measuring

`make psql`, then `SET search_path` to the organization's schema and `EXPLAIN (ANALYZE, BUFFERS)` the query (README
"Database"). `make loadtest-compare BASE=main HEAD=HEAD` measures two commits; record the numbers in the ADR.
