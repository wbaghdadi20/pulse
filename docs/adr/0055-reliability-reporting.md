# 55. Reliability reporting

- Status: accepted, built 2026-12-15 in three parts: a monitor's team history,
  daily figures, and the report.
  The product rules settled before it (availability by checks, a team's figure as the mean
  of its monitors, a deleted monitor still counting for the time it existed, a
  monitor's history staying with the team it was in then) were accepted by the
  owner with the phase 2 plan on 2026-12-10, and UTC days and months on
  2026-12-15 (part 2); the engineering choices are this ADR's.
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

## Part 2: daily figures kept 13 months

### Context

Hourly sums are kept 91 days (ADR 0024), and a report must answer for a calendar
month of the last 12. Something smaller than an hour per monitor has to be kept
longer, and it must say the same as the hours did: a month read in January must
not change in February because its hourly rows expired, nor because the monitor
was deleted or, later, purged (ticket 48).

### Options

#### Which day: UTC, the owner's decision, 2026-12-15

- (a) UTC days and months for every organization. Chosen by the owner: one row per
  monitor and day serves every reader, days are stored once and never recomputed,
  and the uptime endpoint and the breakdown already cut days in UTC. A team in
  UTC-8 sees a month that starts and ends at 16:00 local time; the report says
  its time zone in its answer, and the README says so.
- (b) A time zone per organization. Its days match the clients' calendar, but a
  change of zone rolls every stored day again, and a past day can only be
  recomputed while its raw checks are still kept (`PULSE_RAW_CHECK_DAYS`, a week);
  older days could be cut only at whole hours from `check_hours` (91 days), and
  not at all beyond.

#### What a day holds

> Since 2026-12-26 a day holds time, not hours judged by the freshness rule:
> `eligible_ms`, `judged_ms`, `down_ms`, `degraded_ms`, `maintenance_ms` and
> `checks_due` ([ADR 0065](0065-reports-by-time.md), part 2).

- (a) The hourly counts summed (checks, down, degraded, those in maintenance, the
  latency buckets, codes and causes), plus the day's hours judged by ADR 0047's
  rule: counted, in maintenance, covered. Chosen. The hours are judged with the
  monitor's interval when the day is stored, which is closer to the truth than
  ADR 0047's endpoint, which judges a whole window with the current interval.
- (b) Ticket v2's `hours_with_checks`: an hour with any check. It predates ADR
  0047's freshness rule, under which a daily monitor's check covers the hours
  after it, and would make the report disagree with the uptime endpoint.

#### One row per what

- (a) Per monitor, day and team: a monitor moved during a day gets a row for each
  team, and a team's report sums only its own rows. Chosen. Each hour goes to the
  team the monitor was in when the hour began (part 1's periods); checks are only
  known to the hour once summed up, so the hour is the finest cut that reads the
  same from raw checks and from hours.
- (b) Per monitor and day, with the day's team at midnight: a move costs a team
  up to a day of another team's checks.

#### One definition, or two

- (a) One statement (`monitors/daily.py`, `DAILY`) computes a day from `check_hours`
  before the roll-up's end and from raw checks after, exactly as the uptime
  endpoint reads them, and judges its hours with the uptime endpoint's own SQL,
  now shared (`uptime.JUDGED_HOURS`, used by both). The roll-up stores what it
  returns; the report runs it for the days not stored yet. Chosen: a day reads
  the same before and after it is stored, and coverage has one definition.
- (b) The roll-up computes days its own way and the report reads the hours for
  recent days. Two definitions of every figure, bound to drift.

#### When a stored day is read

- (a) Every stored day is read from `check_days`, and a stored day never changes:
  the roll-up inserts with `ON CONFLICT DO NOTHING` and never goes back. Chosen.
  A month reads the same before and after its hourly rows expire, and after a
  monitor's checks and hours are deleted (the purge).
- (b) Read the hours while they exist, the days after. A month's figure would
  change on the day the hours expire, by whatever a late check or a restore
  changed in between.

#### Where the roll-up runs

- (a) Inside the hourly job (`rollup.hourly()`), after the hours are summed up
  and in the same transaction and 1 s lock timeout. Chosen: no beat entry, no
  ordering between two jobs, and a run that is skipped is caught up by the next.
- (b) A daily beat entry at 00:30: it depends on the hourly run having finished,
  and needs the same catch-up anyway.
- (c) A task chained after the hourly one: more moving parts for the same result.

#### How far it goes in one run

The newest stored day marks how far it has got: days are stored oldest first, in
one statement per run, so no day before it is missing. A run stores the complete
days after it (those whose last hour has settled, as the hourly roll-up waits for
an hour), 31 at most (`DAYS_PER_RUN`), so the first run after the upgrade, which
starts `PULSE_DAILY_ROLLUP_DAYS` back, takes 13 runs for 400 days. A day nobody was
monitored in has no row, so a run starts at the first day a monitor was alive in,
never waiting on an empty stretch. A monitor alive in a day with no check gets a
row of no data: missing data is counted and not covered, never left out.

### Decision

The options marked chosen. `check_days` is a tenant table with no foreign keys (a
purged monitor's days stay, a deleted team's days still count in the organization's
figures), unique on `(monitor_id, day, team_id)` with nulls not distinct
(`uq_check_day`), indexed on `day`. Days and the team periods that ended before
the horizon are deleted at each run; a monitor's open period is kept whatever its
age. `PULSE_DAILY_ROLLUP_DAYS` (default 400, the current month and the 12 before
it) is bounded 92 to 3660 (`pulse.E037`): below 92 a day could be deleted before
the hourly rows it was summed from. The job's log line counts the days summed up
and deleted with the rest.

Checks with no outcome to judge (`invalid`, [ADR 0057](0057-pulse-side-network-failures.md))
are counted apart, in `invalid_checks`, and in nothing else: not in the checks,
the buckets, the codes or the causes, and they cover no hour. The statement reads
them as the hourly roll-up stores them: `check_hours.invalid_checks` before the
roll-up's end, the raw checks' outcome after.

The table comes with `monitors` 0033. 31 days of 500 monitors with a check every
5 minutes, from hourly rows, took 5.1 s
on a development laptop (15,500 rows); the same statement over 30 days for the
report took 5.1 s. With 91 days of hourly rows for those monitors, the first run
after the upgrade (31 days older than any hourly row) took 3.3 s, and a run of 31
days within the hourly rows 5.7 s: the statement reads only the hours of its own
days (8.5 s for the first run when it read up to the roll-up's end).

### Known limits

- A stored day never changes. A check saved for it after it was stored (none in
  normal operation: the hourly roll-up waits five minutes for late checks) is
  not in its figures.
- Checks are given to a team by the hour: a monitor moved at 14:30 counts that
  hour in the team it left. Incidents are given by the second (part 3).
- Days whose hourly rows had already gone before the first run (older than 91
  days at the upgrade) are stored as days without checks: a report says "no
  data" for them, never "up".

### When to revisit

- A run of the daily roll-up passes 10 s for one organization: lower
  `DAYS_PER_RUN`, or move it out of the hourly transaction.
- `check_days` passes 10 million rows in one schema (25,000 monitors at 400 days):
  partition it by month.
- A client asks for reports in its own time zone: a zone per organization, one row
  per local day. Days already stored are recomputed only as far back as their raw
  checks are kept (a week), or at whole hours from `check_hours` (91 days); older
  days stay in UTC.

## Part 3: the report

### Context

acksession counted each month's reliability by hand from the uptime endpoint and
the incident list, monitor by monitor, then averaged them per team. `GET
/t/<slug>/reliability/` gives the same answer from parts 1 and 2: per monitor,
per team and for the organization, over 7, 30 or 90 days or a calendar month of
the last 12.

### Options

#### Availability

> Since 2026-12-26 availability is by time, but not the time of incidents (b): each
> check stands for the time until the next one
> ([ADR 0065](0065-reports-by-time.md), part 2). A monitor whose interval changed no
> longer weighs the days it was checked more often. Coverage, the slow share and
> maintenance are shares of the same time. The counts of checks stay beside them.

- (a) By checks: of the checks outside maintenance that judged something, the
  share not `down`. Chosen (the ticket's rule, the owner's on 2026-12-10): it is
  what the uptime endpoint says, and every check is evidence.
- (b) By time: the share of seconds not inside an incident. A figure contracts
  use, but it depends on N and M (an outage shorter than N checks is no incident)
  and would disagree with the uptime endpoint. Revisit below.

#### A team's and the organization's figure

- (a) The mean of their monitors' ratios, each monitor once. Chosen (the ticket's
  rule): a monitor checked every 30 s does not outweigh one checked every 5
  minutes ten to one. The slow share is a mean of monitors for the same reason.
  Maintenance and coverage are pooled over monitor-hours, which already weigh
  every monitor by its time, not its interval.
- (b) Pooled checks: one large monitor decides the team's figure.
- (c) Weights per monitor: a setting nobody asked for.

A deleted monitor counts for the time it existed: deleting a failing monitor must not
improve a past report (reason written down on 2026-12-28).

The mean is taken over exact fractions and only then made a float, so a team's
`"100.00"` can only come from monitors with no judged check down.

#### Which days

- (a) `days=N` is N whole UTC days, today included up to now, and a month is its
  UTC days. Chosen: a period is made of whole days, every day either stored or
  computed by the same statement, never a stored day mixed with part of itself.
  The uptime endpoint's windows start at an hour; this one at midnight, and the
  answer gives `from` and `to`.
- (b) The uptime endpoint's rolling windows: a period would cut a stored day.

Every stored day is read from `check_days` (part 2), so a figure stays the same
after the monitor's hours expire, after its deletion, and after the purge (ticket
48). The days not stored yet are computed by `daily.figures`. A period older than
`PULSE_DAILY_ROLLUP_DAYS` answers 400 rather than a figure with days missing.

#### How a ratio is shown

- (a) `availability_ratio`, the number, never rounded; `availability_percent`, a
  string floored to two decimals, `"99.99+"` above 99.99% and below 100%,
  `"100.00"` only when nothing judged was down. Chosen: the ticket's `"99.99+"`
  makes the percent a string, and a field that is sometimes a number and sometimes
  a string breaks typed clients. Exactly 99.99% is shown `"99.99"`: the ticket's
  "0.9999 or more" would show `"99.99+"` for a figure that is exactly 99.99, so the
  bound is strict. The judged and down counts are given beside it: the exact
  fraction can be rebuilt.
- (b) One rounded number: 99.996% would read `100.00` with a check down.

Every other percent is a number floored to two decimals, never rounded up.

#### Low coverage

A monitor, team or organization whose coverage is below
`PULSE_LOW_COVERAGE_PERCENT` (default 90, bounded 50 to 100, `pulse.E040`), or
with no hour to judge, has `low_coverage` true and a note naming it: its
availability rests on fewer checks than its schedule. A setting, as acksession may
want another line; 44a's budgets read the same one. Targets and budgets:
[ADR 0060](0060-availability-targets-and-error-budgets.md).

> Since 2026-12-26 each stored day keeps the line it was stored with, and a period
> requires their mean ([ADR 0065](0065-reports-by-time.md), part 4): changing the
> setting changes no past period.

#### Incidents

Per kind, for monitors and aggregates alike (`availability`, `latency`): those
overlapping the period, those still open at its end, their time inside it in
monitor-seconds, the longest, how many recovered or were closed by a deletion in
it, and the mean whole length of the recovered ones (one closed by a deletion
never counts: monitoring stopped, the outage did not end). Each goes to the team
its monitor was in when it opened, to the second, from part 1's periods. One
query reads them all. Each looks up one period by the index `(monitor_id, since)`,
and so does the team shown for a monitor: neither the report's time nor its memory
follows how often a monitor changed teams (since 2026-12-26). With statistics from before
a sudden growth, Postgres can read all of a monitor's periods for each lookup instead
(over 15 s with 12,000 on each of 500 monitors), until autoanalyze has run. A team the
monitor has left keeps the incidents opened in it, and is listed for them even with no
monitor-hour in the period (`monitors` 0, availability null).

"To the second" needs one clock. A period's `since` is the database's
`clock_timestamp()` (part 1's trigger), so incidents open on it too: the incident
rules read `core.db.database_clock()` after locking the monitor's row, as the
incidents opened by hand already did. A move updates that row, so it waits for the
opening or the opening waits for it, and their times are in that order. Before,
the worker's own clock dated automatic incidents: one opened within the hosts'
skew of a move could go to the other team. An incident's end and a maintenance
window's start, which are compared with its opening, are on the database clock
too: otherwise a worker behind it could end an incident before it opened, a
negative duration in the report and the alert.

#### A monitor's team in the answer

The team of its rows that it was in last. Hours go to the team at the hour's
start (part 2), so a monitor moved at 23:30 on the month's last day has all of
the month in the team it left; the answer shows that team, not the new one, which
holds none of its figures. Taken from the monitor's periods, newest first, among
the teams of its rows, in a query of its own, sent only when a monitor has rows in more
than one team.

#### Days not stored yet

The roll-up stores each day just after midnight UTC, so a period's last day or two
are computed in the request. After the upgrade (the first 13 hourly runs store 400
days, oldest first) or after the hourly job stopped, many more can be missing.
With none stored, over 500 monitors and their 91 days of hours, the computation
took 2.2 s for 7 days, 4.7 s for 30 and 12 s for 90 on a development laptop.

- (a) Compute them all: 12 s of a worker and a database connection per request,
  open to every member and API key.
- (b) A `statement_timeout` on the request: the database still spends up to the
  bound on every such request, and whether an answer comes depends on the load.
- (c) Compute at most three days (`report_sums.LIVE_DAYS`: today, yesterday until
  it is stored, and one missed run), and answer 503 with `Retry-After: 900` when
  more are missing. Chosen: the cost is bounded by the data, not the clock, and
  the answer is the same whatever the load. Days before the organization's oldest
  monitor are empty and not counted, as the roll-up skips them too, so a new
  organization with nothing stored yet is never refused.

> Since 2026-12-26 the time of a report is bounded as well: it follows the monitors and the
> incidents of the period, and past 20 s the answer is a 503
> ([ADR 0065](0065-reports-by-time.md), parts 5 and 6).

### Decision

The options marked chosen. The report is read-only (`monitors/reliability.py`),
answers in a fixed number of queries (ten with a team and days not stored yet,
since [ADR 0059](0059-purge.md) added the purged monitors' query), and reads nothing from
another schema: its statements are unqualified and its values parameters. Who may
read it: every member and every API key, as every monitor (ADR 0036). It holds
monitor and team names, counts and causes, no address, contact or incident cause.
Over 500 monitors, 30 days took 0.25 s and 90 days 0.4 s on a development laptop.

> Since 2026-12-26 the report is three routes: the organization, its teams and its monitors,
> the last two in pages, every sum made by Postgres ([ADR 0065](0065-reports-by-time.md),
> part 5). The notes count the teams and monitors with low coverage and do not name them.

### Known limits

- Availability is by checks, not time; a team's figure is a mean of monitors;
  incident time is in monitor-seconds.

  > Replaced on 2026-12-26 by [ADR 0065](0065-reports-by-time.md), part 2: availability is
  > by time.
- p95 latency is read from buckets, within 5% (ADR 0024).
- Days and months are UTC.
- Team periods that ended before the horizon are deleted (part 2). An incident
  opened before the horizon and still overlapping a period goes to the monitor's
  oldest remaining period's team. Only an incident open for more than
  `PULSE_DAILY_ROLLUP_DAYS` can meet this.
- `monitor_team_periods` is bounded by age, `PULSE_DAILY_ROLLUP_DAYS`, and not by
  number: each move adds a row. An organization's API keys can make 600 requests a
  minute, so 864,000 moves a day: about 100 MB a day with the index, and some 40 GB in
  400 days (from 6 million rows measured at 120 bytes each). The hourly job looks through
  the table for old rows, 0.8 s at 6 million. Interval periods had the same growth and
  are folded ([ADR 0065](0065-reports-by-time.md), part 2); these are not.
- A team deleted since keeps its rows: it is listed with `name` null and counts
  in the organization, but `team=<its id>` answers 400.
- A purged monitor keeps its days, its team periods and a summary of each
  incident, so its figures stay; it is listed with `name` null, and a note says
  why ([ADR 0059](0059-purge.md), amended 2026-12-15).
- In the hours after the upgrade, while the roll-up stores 400 days oldest first,
  a period that ends near today answers 503; older months answer as they are
  stored.

### When to revisit

- A client asks for contractual SLA reports, or a published figure is questioned:
  availability by time, from incidents, beside this one.
- The report passes 2 s for an organization: [ADR 0065](0065-reports-by-time.md), part 5,
  says where the time goes.
- `monitor_team_periods` of one organization passes 6 million rows or 1 GB: keep only
  the periods in force at the top of an hour or when an incident opened, or bound the
  changes themselves.
- 503s for days not stored yet seen outside an upgrade: the hourly job is falling
  behind (ARCHITECTURE.md, the roll-up's time), or store the newest days first.
