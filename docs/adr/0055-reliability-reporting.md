# 55. Reliability reporting

- Status: accepted. Part 1 built 2026-12-15 (a monitor's team history). Parts 2
  (daily figures) and 3 (the report) follow in their own pull requests.
  The ticket's product rules (availability by checks, a team's figure as the mean
  of its monitors, a deleted monitor still counting for the time it existed, a
  monitor's history staying with the team it was in then) were accepted by the
  owner with the phase 2 plan on 2026-12-10; the engineering choices are this
  ADR's.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0024](0024-check-retention.md) (hourly sums, 91 days),
  [ADR 0026](0026-schema-per-tenant.md) (one schema per organization, the
  template), [ADR 0034](0034-teams.md) (teams), [ADR 0041](0041-releases-that-stay-compatible.md)
  (expand, then contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft
  deletion, the purge).

## Part 1: which team a monitor was in, and when

### Context

A team's report sums its monitors over a period. A monitor can move between
teams, or to organization level, at any time, and a moved monitor's past must
stay with the team it was in then: moving ERP's failing monitor to Web today must
not improve ERP's last quarter, nor spoil Web's. Pulse kept only the current
team (`monitors.team_id`).

Three writers change it today: `create_monitor`, `move_monitor`, and team
deletion, which moves the team's deleted monitors to organization level
(`teams.services._move_out_deleted_monitors`, ADR 0048). A fourth is the previous
release, which keeps serving on the new schema while a release rolls and after a
rollback (ADR 0041). Incidents need a team too: a team's figures count them, and
an incident can be older than any hourly row it could take a team from.

### Options

#### Where the history is kept

- (a) A nullable `team_id` on `check_hours` and on the daily figures, written by
  the roll-up from the monitor's team at that hour (the ticket's first choice).
  The previous release writes `check_hours` too, without the column: its rows
  read null, which already means "organization level", so a team silently loses
  those hours, and telling the two apart needs a second column and a job that
  fixes the rows afterwards. Incidents would need the same column, with the same
  gap. The migration rewrites every hourly row (91 days x 24 hours x monitors:
  about 1.1 million rows for 500 monitors).
- (b) The monitor's current team. Moving a monitor rewrites both teams' past.
- (c) A table of periods, one row per stretch of time a monitor spent in one team
  (`monitor_team_periods`: `monitor_id`, `team_id`, `since`, `until`, open while
  it is the current one), and readers that join it. Chosen, with the writer
  below.

#### Who writes the periods

- (i) A trigger on `monitors`, after an INSERT and after an UPDATE of `team_id`
  that changes it: it closes the open period and opens the next at one moment.
  Every writer is covered, the previous release, a hand-written UPDATE and any
  future code included, exact to the microsecond. Chosen.
- (ii) Each service writes its period, and an hourly job reconciles the rows the
  previous release changed without one. Three call sites to keep in step, the
  next writer easy to forget, and the previous release's moves known only to the
  hour.

### Decision

(c) with (i). The table is in each organization's schema (a tenant table of the
`monitors` app), with no foreign key: a period outlives its monitor's purge
(ADR 0048) and its team's deletion, so a deleted team's history still counts in
the organization's figures. `uq_monitor_team_open` (unique `monitor_id` where
`until` is null) holds one open period per monitor; `ck_monitor_team_period`
holds `until >= since`; an index on `(monitor_id, since)` serves "the team at a
moment".

The function `monitor_team_history()` is created in each schema, as the table
is; it names its table from `TG_TABLE_SCHEMA` with `format('%I', ...)`, so it
never depends on `search_path`, and both ends of a move take one
`clock_timestamp()`, the clock `deleted_at` uses. Two triggers call it:
`monitor_team_created` after every INSERT, and `monitor_team_changed` after an
UPDATE of `team_id` whose value changed (a `WHEN` clause cannot read the old row
on an INSERT, hence two). The function runs in the transaction of the monitor
write: one UPDATE of at most one row, one INSERT. The open period's row is locked
after the monitor's, and nothing else locks it, so the lock order of ADRs 0034
and 0040 is unchanged.

A moment belongs to the team of the newest period that started at or before it;
a moment before a monitor's first period belongs to that first period. Its
`created_at` is the API's clock, taken moments before the INSERT, and `since` the
database's, so the two are never compared exactly: a reader counts the creation
hour as provisional (ADR 0047), and the backfill's `since = created_at` makes that
first period start at the API's clock.

The migration (`monitors` 0030) creates the table, the function and the triggers,
then gives each monitor, deleted ones included, one open period in its current
team from its `created_at`, in one transaction per schema: `CREATE TRIGGER` locks
`monitors` against writes until the commit, so no write slips between the trigger
and the backfill. The previous release never reads the table, and its writes fire
the trigger, which inserts only into a table of the same schema: an expand step
(ADR 0041).

A new organization's schema is cloned from the template, the function and the
triggers with it (`tests/orgs/test_schemas.py` compares both). A restore of one
organization (`pg_restore --schema`) loads the rows before it creates the
triggers, so each period comes back once, and the restored schema goes on
recording (`backup/test_backup.py`).

### Known limits

- History starts at the migration: each monitor is taken to have been in its
  current team since its creation. A monitor moved before the upgrade has its
  earlier time counted in its current team. The release notes say so.
- Pulse's first trigger. Whoever changes `monitors` (a new column is fine; a
  rename of `team_id` or of the table is not) reads this part first: the trigger
  names the column, and the function names the table.

### When to revisit

- A writer must move many monitors at once (a bulk move): the trigger then runs
  once per row, which is fine for hundreds and should be measured for more.
- Postgres is replaced by a store without triggers, or the schema-per-organization
  model changes (ADR 0026): (ii) becomes the writer.
