# 65. Reports by time

- Status: accepted. Part 1, the interval history, built 2026-12-25; part 2, the time
  each check stands for, stored per hour, part 3, dated targets and the verdicts by
  them, part 4, the coverage each day requires, part 5, the report in pages, and part 6,
  how long a report may keep an API process, built 2026-12-26; part 7, how much of an
  incident Pulse saw, built 2026-12-27.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then
  contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft deletion),
  [ADR 0024](0024-check-retention.md) (hourly sums),
  [ADR 0055](0055-reliability-reporting.md) (the reliability report; its part 1 is
  the model for this one), [ADR 0060](0060-availability-targets-and-error-budgets.md)
  (targets), [ADR 0061](0061-deleted-organizations.md) (deleted organizations).

## Part 1: when each monitor was monitored, and at which interval

### Context

How much of last month a monitor's checks cover depends on how often it was to be
checked then, and on when it was to be checked at all. Pulse keeps only today's
`monitors.interval_s` and `deleted_at`. A monitor moved from 60 s to an hour
yesterday would have its whole month judged at an hour. What the interval was cannot
be found out later, so the history starts before anything reads it.

Four writers change the two columns: `create_monitor`, `update_monitor`,
`delete_monitor` and `restore_monitor`. A fifth is the previous release, which serves
on the new schema while a release rolls and after a rollback (ADR 0041). v0.2.0 has
no `deleted_at`: it removes the row.

Deleting an organization stops its monitors too, and writes nothing on them: only
its row in `public` changes (ADR 0061).

### Options

#### Who writes the history

| Option | Gives | Costs |
| --- | --- | --- |
| **A trigger on `monitors`** | every writer is covered: v0.2.0, a hand-written UPDATE, code not written yet | a second function to know about when `monitors` changes |
| Each service writes its period | plain Python | a change made by v0.2.0 is lost, and nothing shows that it is |

#### Where a monitor's history starts at the upgrade

| Option | Gives | Costs |
| --- | --- | --- |
| **At the migration** | only what is known is stored | earlier time has no period: a reader needs a rule for it |
| At its creation, with today's interval | no time without a period | a guess stored as a fact, which nobody can tell from a record later |

A monitor already deleted at the migration gets one period of no length, at its
`deleted_at`: it holds the interval, and no time.

#### The time an organization was deleted

Left alone, each open period runs through it. After a restore, up to
`PULSE_GRACE_DAYS` days would count as time without checks, for every monitor.

| Option | Gives | Costs |
| --- | --- | --- |
| **Split the open periods at the restore** | one statement, where the restore writes in the schema already; nothing to do if it is never restored | until the restore the periods stay open; nothing reads a deleted organization's |
| Close them at the deletion | the history is right at once | the deletion, which locks only the organization's row, would write in its schema and wait for the locks there |
| Say it as a known limit | nothing to build | every figure of a restored organization is wrong for as long as the period includes those days |

#### Overlapping periods

An overlap would count the same time twice. The writers never make one: they hold
the monitor's row, and open no period before the last one ended.

| Option | Gives | Costs |
| --- | --- | --- |
| Only a unique index: one open period per monitor | nothing else to maintain | an INSERT by hand, or a mistake in a later writer, can overlap an ended period, and nobody sees it |
| **An exclusion constraint on the monitor and the time, the id written as a range of one (`int8range(id, id, '[]')`)** | the database refuses any overlap, a second open period included; no extension | a GiST index; a later writer with a mistake fails the monitor's write instead of storing a wrong history |
| The same with the plain id | a plainer definition | the `btree_gist` extension in every installation |

A refusal must not reach the previous release's writes. It cannot: their periods come
from the same trigger, and where no periods overlap, ending the open one and opening
the next after every end cannot make an overlap. A test runs random changes,
deletions and restores, dated up to three days off either way.

### Decision

`monitor_interval_periods` (`monitor_id`, `interval_s`, `since`, `until`), in each
organization's schema, with no foreign key: a period outlives its monitor's purge.

| Event | Periods |
| --- | --- |
| A monitor is created | one opens |
| Its interval changes | the open one closes, the next opens at the same moment |
| It is deleted | the open one closes at `deleted_at`, to the microsecond |
| It is restored | one opens |
| Its row is removed (v0.2.0) | the open one closes |
| Its interval changes while it is deleted | none: the restore opens one at the new interval |
| Its organization is restored | the open one ends at the organization's `deleted_at`, another opens at the restore |

```text
          interval changed       deleted        restored
 |-- 60 s --------|-- 3600 s ------|     gap      |-- 3600 s -->  open
                  same moment         not monitored
```

**Two periods that touch: the interval changed. A gap: nobody asked Pulse to watch.**

- The function `monitor_interval_history()` works as the team history's does (ADR
  0055, part 1): one in each schema, its table named from `TG_TABLE_SCHEMA`, in the
  transaction of the write, its row locked after the monitor's.
- Times are the database's clock. If that clock steps back, a period never ends
  before it began (it then has no length), and the next never opens before the last
  one ended. No write is refused.
- The organization's restore is `monitors.intervals.resume`, called by
  `restore_organization` under the lock on the organization's row. It locks the
  monitors in id order, then their periods, as the other writers do: the previous
  release still writes in a deleted organization while a release rolls.
- `ex_monitor_interval_overlap` refuses overlapping periods, so a monitor has at most
  one open; `ck_monitor_interval_period` holds `until >= since`.
- The migration (`monitors` 0037) is an expand step: v0.2.0 never reads the table,
  and what it writes on `monitors` fires the triggers. It locks `monitors` against
  writes while it adds them and writes one row per monitor.
- Periods are deleted with the days they belong to, once they ended more than
  `PULSE_DAILY_ROLLUP_DAYS` days ago. A purge leaves them: they hold ids, seconds and
  times.

### Known limits

- Before the migration there is no history. Nothing in the table says what the
  interval was then.
- Changes of maintenance windows are not recorded: each check carries its own mark.
- An organization restored from a backup gets its periods as the dump had them. The
  time from the dump to the restore stays inside the open ones, so it reads as
  monitored time whose checks are missing.
- The previous release, while a release rolls or after a rollback, still serves and
  checks deleted organizations (ADR 0061, "Known limits"). A restore splits only the
  open period. If an interval was changed while the organization was deleted, the
  time from the deletion to the last change stays monitored time, and only the time
  from that change to the restore is a gap.
- After a clock that stepped back by an hour, up to an hour of a restored monitor's
  time can be missing from its history: its new period opens where the last one ended.
- The history is in no answer of the API.

### When to revisit

- Another way to stop a monitor's checks is added, such as pausing: it must close
  the period, by the trigger if it is a column of `monitors`.
- A client questions a figure and needs to see the intervals behind it: show the
  history through the API.
- `ex_monitor_interval_overlap` ever refuses a write of a monitor: a writer does not
  hold the monitor's row, or opens a period before the last one ended.
- Postgres is replaced by a store without triggers, or the schema-per-organization
  model changes (ADR 0026): the services become the writer.

## Part 2: the time each check stands for

### Context

Every figure counts checks, and coverage counts hours with a check in them. So:

- **An interval change re-weights the past.** Two hours down at one check a minute,
  then the interval set to 10 s for the rest of November: 99.936% by checks, 99.722%
  by time.
- **One check in 60 reads as full coverage**, since each hour has one.

Raw checks go after a week. What an hour's checks stood for has to be stored with the
hour, before anything can be computed from it.

### Options

#### How long a check stands for

From its start until the next check's start, whatever that one found, and never longer
than a bound. Simulated with the scheduler's own rule, the share of time covered:

| Bound (interval `i`) | Healthy, worst of 13 intervals | 10% lost, 60 s | Every other lost, 60 s |
| --- | --- | --- | --- |
| `i` | **83.3%** (15 s) | 89.5% | 50.0% |
| **`i` + a grace of min(10 s, `i`/2)** | 96.7% (12 s) | 91.2% | 58.3% |
| `1.5 i` | 96.7% (12 s) | 94.2% | 75.0% |
| `2 i` | 100% | 98.7% | **99.9%** |
| the freshness limit, max(`3 i`, 180 s) | 100% | 99.9% | **100%** |

The scheduler ticks every 10 s, so a healthy check can be that late: `i` alone
punishes it. `2 i` and the freshness limit hide lost checks, and a bound in proportion
to `i` forgives a daily monitor 12 hours.

#### Where the time is stored

| Option | Gives | Costs |
| --- | --- | --- |
| **Four nullable columns on `check_hours`** | one row, one statement, no join | a slow monitor gets a row for hours without a check |
| A second table | `check_hours` stays as it is | double the index, a join in every read |
| The whole slot on the check's own hour | no extra rows | a daily check gives one day 24 hours of the next |

Milliseconds, because rounding each hour to a second can move a 99.999% figure.

#### The hours v0.2.0 summed up before the upgrade

They have counts, and neither the interval nor the gaps.

| Option | Gives | Costs |
| --- | --- | --- |
| **Estimate: the hour counts whole, shared by its checks** | 91 days of figures close to today's; 6 of 60 down is 6 minutes | lost checks in those hours do not show |
| Compute the last week again from raw checks | a measured week | uses today's interval, so it is wrong for exactly the monitors whose interval changed |
| Leave them unknown | nothing guessed | 91 days read as "not observed" |

#### The hours v0.2.0 sums up after a rollback

The interval history goes on under v0.2.0 (its trigger is in the database), and the raw
checks are kept for a week.

| Option | Gives | Costs |
| --- | --- | --- |
| **Sum them up again from their raw checks**, and estimate only those whose checks are gone | measured like any other hour, lost checks included | the second upgrade's first run is longer |
| Estimate them all | one path | hours with nine checks in ten lost read as fully observed, after targets exist to judge them by |

#### How an estimate is told from a measure

| Option | Gives | Costs |
| --- | --- | --- |
| **A boolean on the row, `time_estimated`** | every estimate is known by itself, whatever the reason | one column, dropped with the estimate |
| "Before the monitor's first period" (part 1) | no column | not enough: after a rollback longer than the raw checks are kept, estimates come after it |

#### Where the estimate runs

| Option | Gives | Costs |
| --- | --- | --- |
| **In the hourly job, 31 days of hours a run, oldest first** | the migration stays instant; hours v0.2.0 writes after a rollback are estimated at the next upgrade | three runs until all are done |
| In the migration | done at once | a long migration, and nothing for a rollback's hours |

#### What a figure is a share of

| Option | Gives | Costs |
| --- | --- | --- |
| **Everything by time**: availability, coverage, the slow share, maintenance; counts of checks and the p95 stay beside them | one rule, and an interval change moves no past figure | past figures move once, at the upgrade |
| Only availability by time | fewer changes | coverage still says 100% for one check in 60 |
| The time of incidents | what contracts often use | depends on the thresholds N and M; an outage shorter than N checks is nothing |

#### Where a window starts

| Option | Gives | Costs |
| --- | --- | --- |
| **The top of its first hour, the 7-day one too** | counts and time cover the same checks, before and after the hour is summed up | up to an hour more than N days |
| The exact moment, for 7 days | as v0.2.0 | a second rule for a slot cut at the window's start, and figures that disagree with the 30-day window's |

#### Very many interval changes

Coverage divides by the monitored time, which the interval periods say. Each change
of an interval adds a period, and one organization's API keys can make 36,000 an hour
(600 requests a minute). Read as they are, a day of that on one public monitor made
every 90-day read of the organization take over 9 s.

| Option | Gives | Costs |
| --- | --- | --- |
| **Fold the periods that began and ended inside one past hour into one row of that hour** | what a read costs follows the hours it covers; a monitor nobody changes thousands of times costs nothing | a second table to read; one more step in the hourly job |
| A total for every monitor and hour | one simple read | 91 days of rows for 500 monitors to save work almost no monitor makes: 94 bytes a row, 15 s to fill, and 1.7 s more for a read of all 500 |
| A limit on changes a day | nothing to build | no number that is not a guess; a customer's script refused for a cost Pulse can remove; still grows for as long as periods are kept |

### Decision

**The slot.** A check started at `t`, when the interval was `i`, stands for the time
from `t` until the first of: the next check's start; `t + i + min(10 s, i/2)`; the
moment monitoring stopped.

```text
 interval 60 s, the check of 10:03 lost
 10:00       10:01        10:02               10:03:10      10:04
 |--- up ----|--- down ---|--- up ---- + 10 s ---|  unknown  |--- up ---
```

| The check | Its slot is |
| --- | --- |
| made during maintenance, whatever it found | `maintenance_ms` |
| `up`, `degraded`, `down` | `judged_ms`; the last two also in `degraded_ms`, `down_ms` |
| `invalid` | in no column: unknown time |

- `i` is the interval in force at `t` (part 1). A later change never lengthens or
  shortens a slot.
- Monitored time counts from one grace after a creation or a restore: the first check
  cannot come sooner. A monitor older than the history counts from its creation.
- A slot that crosses an hour is cut there, and each hour stores its own part. So an
  hour in which no check started has a row, with `checks` 0, when an earlier check
  stands for part of it. An hour with neither a check nor a slot has no row.
- Times are cut to the millisecond first, so sums are exact: the same hours come out
  however many runs summed them up.

| Worked example | Judged | Down |
| --- | --- | --- |
| November at 60 s, 2 hours down | 43,200 min | 120 |
| the same, at 10 s from the day after | 43,200 | 120 |
| 12 h up at 60 s, then 12 h down at 15 min | 1,440 | 720 |
| a day at 60 s with one check in 60 made | 28 | 0 |
| one check lost in an hour at 60 s | 59.17 | 0 |
| workers stopped from 10:20 to 10:50 | 30.17 of 60 | 0 |
| a daily check at 18:00 fails | that day 1,440, the next 1,440 | that day 360, the next 1,080 |

**Storing it.** `monitors/timeline.py` holds the rule as SQL. The roll-up's statement
(ADR 0024) uses it, so counts and time come from one snapshot. It also reads the newest
check before the first hour it sums up, whose slot may reach in. For that, raw checks
of the 86,410 s before the first hour not summed up are kept (the longest interval and
its grace), even with `PULSE_RAW_CHECK_DAYS=1`.

**Measuring v0.2.0's hours after a rollback.** The roll-up begins again at the first
hour without time that lies after the start of the interval history and after the last
hour that lost checks: one whose rows count more checks than are left. So an hour's
counts are never replaced by those of the few checks a delete left (ADR 0024). At the
next upgrade every hour of a rollback shorter than `PULSE_RAW_CHECK_DAYS` less a day is
measured whole.

**Estimating the others.** `monitors/estimates.py`, in the same transaction, after
the roll-up. Each row it fills has `time_estimated` true: **no verdict may rest on
one** (the parts that read the time must carry the mark into the day).

- A row without time gets its hour whole, as far as the monitor was monitored in it,
  shared by its checks.
- For an interval over an hour, a check also covers the hours without a row after it,
  up to one interval and never past the next check.
- The interval is the shortest in force during the hour, or the first one known.
- A day is not stored in `check_days` while one of its hours waits: a stored day never
  changes.

**Reading few periods.** Each change of an interval adds a period, and the rate limits
let one organization's API keys make 864,000 a day (600 requests a minute). The rule
reads only the periods from a day before the first hour summed up, by the index. Each
check gets its period's values in one pass over both, sorted, never by a join: whatever a
join's condition, Postgres can choose to compare every check with every period when it
expects few of them. One monitor's changes in the last day, beside 500 monitors with 20
periods each:

| Changes | Hours summed up | Takes | With a join |
| --- | --- | --- | --- |
| 1 | 24 | 5.6 to 7 s | 4.3 to 7 s |
| 100,000 | 1 | 1.4 s | 3.8 s |
| 100,000 | 24 | 9 s | 83 s |
| 860,000, about the most the limits allow | 1 | 8 to 9 s | 8 to 28 s |

860,000 changes spread over 400 days take 0.1 s: older ones are not read.

**The figures.** For a window, a day, a team:

| Figure | Is |
| --- | --- |
| availability, `uptime_percent` | 1 - down / judged |
| coverage | judged / (monitored - maintenance) |
| `maintenance_percent` | maintenance / monitored |
| the breakdown's `slow_percent`, the report's slow share | degraded / (judged - down): of the time up, as in v0.2.0 of the correct answers |
| `checks_due`, `completion_percent` | the checks the interval in force asked for, and the share of them made |

- Unknown time is never up: it lowers coverage, and is given as
  `unobserved_minutes`.
- `coverage_percent` and `completion_percent` are floored, so 100 means all of it. The
  report floors its shares; `uptime_percent`, `maintenance_percent` and `slow_percent`
  are rounded, as in v0.2.0.
- Hours not summed up yet are measured from raw checks by the same SQL
  (`uptime.time_statement`), so no figure moves when the job runs. v0.2.0's hours
  without time are estimated in the read by the job's own SQL (`estimates.HOURS`), the
  hours a slow check covers after its own included, so the figures are the same from the
  first request after the upgrade on. A read first asks for the oldest hour without a
  time, of any monitor: a slow check's hours can wait without a row of their own. The
  partial index `ix_check_hour_waiting` (`monitors` 0044) holds those hours only, so the
  question takes 0.3 ms (40 ms once after each of the three runs; each time while a dump
  or another old snapshot is open). When there is none, the
  estimate is not in the statement at all. While there are some, it cuts the rows, the
  periods and the runs of monitoring into hours and adds them up in one pass, never a
  join: the cost is their sum.

  | 90 days, 500 monitors stored | While hours wait | After the three runs |
  | --- | --- | --- |
  | One monitor | 14 ms | 4 ms |
  | The status page, 20 public monitors | 0.33 s | 0.15 s |
  | All 500 | 6.7 s | 1.3 s |

  While hours wait, one monitor changed 36,000 times in three hours is read in 0.16 s, and
  108,000 times in 0.46 s.
- `check_days` holds the day's times and `checks_due` (`monitors` 0042).
  `time_estimated` is true for a day when it is for one of its hours, and the report's
  notes say until which day it is.
- The public page's ETag changes with each new minute of unobserved time, so a page
  with a gap is sent again more often.

**Folding.** After the hours are summed up, `monitors/folding.py` moves each period
that began and ended inside one of them into `folded_hours` (`monitors` 0043): the
monitored time, the checks due and the shortest interval of the hour. Every reader cuts
time at the top of an hour, and both sums add up over periods, so no figure moves.

- These periods stay: a monitor's first (its creation is read from it); the one its
  newest check before the end began in, whose slot can still reach further; every one
  that crosses the top of an hour. So a monitor keeps about one period and one row for
  an hour at most.
- Nothing is folded from the first hour without its time on: measuring and estimating
  it need the exact periods.
- `counts_from` on each period says since when its unbroken run of monitoring counts:
  a run whose first periods are folded keeps its grace. The trigger writes it, so the
  previous release's changes have it.
- The job folds 50,000 periods a statement, each in a transaction of its own, and
  stops after 20 s for one organization, or when a lock is not free within 1 s. The next
  run goes on, and a warning says so. Figures are the same at every moment in between.
- It starts with the newest periods. Those that stay add up: one for each monitor ever
  created, at the limits 7 million in 8 days, about what 20 s can look at. Oldest first,
  a run would then never reach the last hour's changes; newest first, it always does,
  and only a backlog waits.

**Postgres's JIT is off** on Pulse's connections. Postgres guesses the cost of these
statements far too high, and compiled them for seconds to run them in a fraction of one:

| 500 monitors, 91 days | JIT on | off |
| --- | --- | --- |
| The report, 90 days | 2.8 s | 0.57 s |
| Daily figures of three days not stored yet | 2.6 s | 0.63 s |
| The hourly job | 5.5 s | 3.4 s |
| One hour summed up | 0.30 s | 0.24 s |
| The status page, 20 public monitors | 0.29 s | 0.25 s |
| Uptime; breakdown per day, one monitor, 90 days | 48; 41 ms | 47; 37 ms |

Measured with 500 monitors at 60 s, 20 of them public, 91 days, on a shared development
machine; the changes are one monitor's, at the most the API's limits allow:

| 90-day read | Nobody changes intervals | One day of changes, not folded | A week of them, folded |
| --- | --- | --- | --- |
| Uptime, one monitor | 0.05 s | 9.5 s | 1.0 s |
| The status page | 0.25 s | 9.1 s | 1.1 s |
| The report | 0.57 s | 9.5 s | 1.4 s |

The last column was read with the newest hour's 38,570 changes still to fold: they are
most of it. When no hour waits, the same reads take 0.25 to 0.7 s.

| The fold | |
| --- | --- |
| Nothing to fold, 500 monitors | 0.08 s |
| An hour of changes at the limit (36,000, less than a batch) | 0.3 s |
| A week of them (6 million, 1.5 GB) | five runs of 20 s at most: 1.4 million or more a run, 39 hours of changes |
| What the week leaves | 167 rows of `folded_hours`, a period for each hour |

The other organizations wait for one that folds: with 20 s each, 180 of them would have
to be folding a backlog at once to fill an hour.

**The migration** (`monitors` 0041) is an expand step. v0.2.0 goes on writing its
columns, and the four times stay null. `ck_check_hour_time` holds them together:
all null, or `down_ms + degraded_ms <= judged_ms` and
`judged_ms + maintenance_ms <= 3,600,000`.

Measured on Postgres 16, 500 monitors at 60 s, 91 days of v0.2.0's own rows (1.09
million), on a shared development machine:

| | |
| --- | --- |
| Two hours summed up, counts and time | 0.3 s |
| One estimate of 31 days (372,000 rows) | 3.2 to 5 s |
| 48 hours summed up again after a rollback (1.4 million checks) | 6 s |
| Looking for hours to estimate when there are none, twice a run | 0.3 s each |
| `check_hours` before, after the estimate | 208 MB, 435 MB; later rows reuse the space |

### Known limits

- Intervals of 11 to 13 s lose up to 3.3% of their time on a healthy Pulse: the
  scheduler's 10 s tick does skip them.
- The bounds of a maintenance window are those of the checks made in it. A daily
  monitor whose one check falls in a window has its whole slot in maintenance.
- In an overload, late checks leave unknown time, so an outage at that moment weighs a
  little less.
- An estimated hour shows no lost check.
- After a rollback longer than the raw checks are kept less one day (six days by
  default), the first hours measured can miss the end of a slow monitor's slot: v0.2.0
  does not keep the day of checks before the first hour to sum up. That time is unknown.
- The estimate still compares each hour with each period of its monitor. That matters
  only after such a rollback, for a monitor changed very many times during it.
- A folded hour keeps only its shortest interval. An estimate that needs an hour's
  interval takes that one, which can leave time unknown, never count it twice.
- An organization with millions of periods that stay takes its 20 s in every hourly run,
  though there is nothing left to fold: the others wait that long.
- The hour under way is not folded yet: a monitor changed 36,000 times in it makes the
  reads that include it slower until the next run.
- Undoing the migration (`monitors` 0043) loses the time of folded hours: coverage and
  the checks due of those hours lack it. Going back to the previous release does not
  undo it.
- An outage between two checks is not seen, and one failed check a day stands for a day.
- When no hour of an organization has had a check for longer than
  `PULSE_RAW_CHECK_DAYS`, the raw checks of its last day stay until checks run again.

### Deferred

| Not done | Why | When to revisit |
| --- | --- | --- |
| Removing the estimate, and making the columns `NOT NULL` (`time_estimated` can go once the last estimated hour has, 91 days later) | v0.2.0 can still write rows without them | the release after 0.3.0, when v0.2.0 is no longer the previous release |
| A history of maintenance windows | each check's mark is enough at normal intervals | someone disputes the maintenance of a slow monitor |
| Correcting v0.2.0's hours by guessing old intervals | no known installation with real data | one turns up |

### When to revisit

- The scheduler's tick changes: the grace is that tick.
- `MAX_INTERVAL_S` grows: more raw checks must be kept.
- The hourly job takes over 5 s for one organization when it has nothing to estimate.
- The warning that a run could not fold everything comes in two runs in a row for one
  organization: changes come faster than they are folded.
- `folded_hours` has a row for more than one monitor-hour in ten: totals for every hour
  would then cost little more, and be simpler.

## Part 3: from which day a target applies

### Context

A monitor and a team each hold one availability target, the one last set (ADR
0060). The report judges every period by it, so a target lowered today turns last
month's "missed" into "met", and a purged monitor or a deleted team loses its past
verdicts with its row. For a verdict that stays, each target needs the days it
applied to. As in part 1, that cannot be found out later, so it is recorded before
the report reads it.

Three services write a target: `create_monitor`, `update_monitor` and
`change_team`. No release has the two columns: they first ship together with this
history.

### Options

#### When a change applies

| Option | Gives | Costs |
| --- | --- | --- |
| **From the next UTC day** | a day, the smallest thing the report stores, has one target; no day already begun is judged by a target set after it began | a target set this morning is not in force until tomorrow |
| At once, inside the day | no wait | a day with two targets has no figures to judge either by: `check_days` holds whole days |
| From the day it was set | no wait either | a bad day's target could be lowered before the day is over |

A target given when a monitor is created applies from that day: the monitor has no
figure before it. The day is the UTC day of `created_at`. A team is created
without a target.

#### Who writes the history

| Option | Gives | Costs |
| --- | --- | --- |
| **The services, in the transaction that changes the column** | one Python function for monitors and teams, its rules (the last change of a day, a cancelled one) tested as code | a target changed by a hand-written UPDATE is not recorded |
| A trigger on each table, as part 1's | that UPDATE is recorded too | the same rules in PL/pgSQL, in two apps. Part 1 needs one because the previous release writes `interval_s` and removes rows; no release writes a target without this history |

#### What is stored

| Option | Gives | Costs |
| --- | --- | --- |
| **A version per change: `effective_from`, and the target or null** | one unique key keeps versions from overlapping, and a change closes nothing | the end of a version is read from the next one |
| Periods with a start and an end, as part 1's | an end in each row | two rows to keep in step at each change, and an exclusion constraint. Part 1 needs ends for its gaps; here a gap is a version with null |

#### Targets set before the migration

They apply from the UTC day after it. Since when each was in force is not known in
the table, and a guess would look like a record. The audit log holds the changes,
but they were made when a target judged every period. Only installations built from
untagged `main` have any.

### Decision

`monitor_target_versions` (`monitor_id`, `effective_from`, `availability_target`,
`set_at`) and `team_target_versions` (`team_id`, the same), in each organization's
schema, with no foreign key: a version outlives its monitor's purge and its team's
deletion. **A day belongs to the version with the newest `effective_from` on or
before it.** Nothing runs at midnight.

| Event, on UTC day D | Versions |
| --- | --- |
| A monitor is created with a target | one from D |
| A target is set or changed | one from D+1 |
| It is changed again on D | the one from D+1 is replaced |
| The target in force on D is set again | the one from D+1 is deleted |
| A target is removed | one from D+1, null |
| The stored target is sent again | none |
| The monitor or team is deleted, restored or purged, or the monitor moves | none |

```text
 day             1        2 ... 9      10             11 ... 14   15
 target last set 99.9     99.9         99.5, 99.0     99.0        99.0
 in force        (none)   99.9         99.9           99.0        99.0
 versions                 99.9 from 2                 99.0 from 11
```

- `monitors/target_history.py` writes them, under the row lock the service already
  holds on the monitor or the team. The hourly job, which takes no such lock,
  deletes only versions no change touches. Of two changes at once the second waits and replaces the first's version. A change that
  waits for a deletion is a 404 and writes nothing.
- D is read from the database's clock, after the lock. If that clock steps back
  over midnight, versions dated later than the new D+1 are replaced too, so the
  last change always wins. No change moves the target of a day up to its own D.
- A monitor's and a team's answers keep `availability_target`, the one last set,
  and add two read-only fields: `availability_target_from`, the first day of the
  newest version, and `availability_target_in_force`, today's target. `_from`
  alone would not say what applies while a change is pending.
- `uq_monitor_target_version` and `uq_team_target_version` allow one version per
  day; `ck_monitor_target_version_range` and `ck_team_target_version_range` hold
  the range of ADR 0060.
- The migrations (`monitors` 0039, `teams` 0004) are expand steps: v0.2.0 reads and
  writes neither the tables nor the columns they come from.
- The hourly job deletes a version once another one had replaced it by the oldest
  day kept (`PULSE_DAILY_ROLLUP_DAYS`), and every version of a monitor or team that
  has neither a row nor a day kept. The one in force on the oldest day stays,
  whatever its age.

### The verdicts

The report (ADR 0060, part 2) gave one verdict for a period, by the target of now, and
a team's stood on its pooled coverage: nine monitors fully observed hid a tenth that
Pulse saw 10% of the time, or never.

#### A period with two targets

| Option | Gives | Costs |
| --- | --- | --- |
| **A verdict for each stretch of days with one target** | each day is judged by its own target; nothing is averaged | `target` becomes a list |
| One verdict, by the mean target | one line | 15 days at 99.9 and 15 at 99.5 have no common promise: a miss in one is hidden by the other |
| The period's last target | one line | a target lowered on the 30th judges the 1st |

#### When a team has no verdict

| Option | Gives | Costs |
| --- | --- | --- |
| **While any monitor with time to observe was observed less than its days required** | missing data is never success; the rule of a single monitor | one badly observed monitor in fifty takes the team's verdict; the report names it |
| By the pooled coverage | a verdict more often | the fault above |
| By the monitors in the mean only | as the first, nearly | one Pulse never saw is not in the mean, so it does not count |
| Leave such monitors out and judge the rest | a verdict more often | can turn a miss into "met" |

A certain miss has no verdict either, as for a monitor; its budget still shows it.

#### Decision

- `targets` replaces `target` in each team and monitor of the report: an item for each
  version with a day of figures in the period, `from` and `to` its first and last day in
  it. Days without a target are not listed. Each item has the availability, coverage and
  budget of its own days. The report and its `target` were in no release, so nothing is
  deprecated (ADR 0041).
- A team's item counts each monitor for its days in that team, and names in
  `low_coverage_monitors` those that stop its verdict (ten at most, with their number
  beside it). One in maintenance all the time
  has no time to observe and stops nothing. The mean, and every other figure, is as
  before.
- **No verdict rests on estimated time** (part 2): with a day marked `time_estimated`,
  `met` is null and `reason` is `estimated_time`. The first target of an installation
  applies after its upgrade, so this happens only after a rollback to v0.2.0 and a
  second upgrade. `insufficient_coverage` is said first when both hold.
- A verdict on stored days reads those days and the versions, nothing else: a later
  change of target, interval or setting, a move, a deletion or a purge does not move it.
- With `?team=`, a monitor's item is judged on its days in that team, while `from` and
  `to` show the whole stretch: the same days can be met in one team and missed in all.
- Each day of `check_days` is summed under the version in force on it, in one statement
  per page (part 5).

### Known limits

- A monitor counts as not observed from about 10 s after its creation until its first
  result. While that is more than a tenth of its life its team has no verdict. A first
  result on time ends it. **Deleted before a first result, or soon after a late one, it
  leaves its team without a verdict for that stretch for good**, as its days are stored;
  so does a monitor moved in for an hour and half observed. `low_coverage_monitors` names
  it, and `reliability/monitors/?team=<id>` shows it with few or no `checks` and, if
  deleted, a `deleted_at` just after it began. The team's availability and budget are
  still given. Leaving out monitors deleted without a result was not built: their purge
  removes what tells them from one Pulse failed to check, and would change the verdict.
- A target changed in SQL, not through Pulse, changes the column and not the
  history. The next change through Pulse is recorded as usual.
- A change that reads the clock just before midnight and commits just after it
  applies from the day it committed in.
- A monitor whose row the previous release removes (v0.2.0 has no soft deletion)
  loses its versions at the next hourly run: it leaves no `purged_monitors` row.
- Not built, each with what would bring it back:
  - A target for part of a day, or from a past or a chosen future day: a contract
    whose target starts on a fixed date.
  - Approving a change of target: an organization that must control who loosens one.
    The audit log says who did.
  - The history in the API: someone needs to see a target's past outside the report.
  - One verdict over several stretches, and minutes for a team's budget (ADR 0060).

### When to revisit

- Teams have no verdict most months because of one monitor: the rule, or that monitor's
  coverage, needs a look.
- A release writes a target without this code, or targets are changed in SQL as a
  routine: a trigger becomes the writer, as in part 1.
- `uq_monitor_target_version` or `uq_team_target_version` ever refuses a change: a
  writer does not hold the row's lock.
- Reports in an organization's own time zone are wanted: a day is then no longer a
  UTC day, for the targets and for `check_days`.

## Part 4: the coverage a period requires

### Context

A period observed less than `PULSE_LOW_COVERAGE_PERCENT` (ADR 0055) has
`low_coverage`, a note, and no verdict on its target (ADR 0060). The report read the
setting of now for every period, so raising it took last month's verdict away, and
lowering it gave a verdict to a month that had none. Days are stored for good; what
they required was not.

### Options

| Option | Gives | Costs |
| --- | --- | --- |
| **Each stored day keeps the line; a period requires their mean, each day weighing its eligible time** | a change moves no stored day; a month with two lines requires something between them | a smallint per stored day |
| The line of the period's last day | one value to read | a month half at 90 and half at 80 would pass with 81% |
| A dated history of the setting, as part 3's | the exact moment of each change | the setting is an environment variable: nothing sees it change |
| The setting of now | nothing to store | the past moves; that is the fault |

### Decision

`check_days.coverage_line` (`monitors` 0045), written by the daily roll-up from the
setting of that moment, never changed after. `ck_check_day_coverage_line` holds the
setting's own bounds, 50 to 100.

> **required = the sum over the days of (the day's line x its eligible time).** The
> coverage is enough when judged time x 100 is at or above it, in whole numbers.

November, one monitor, 43,200 eligible minutes, 86.65% observed; the line was 90 until
the 15th and 80 after:

| Rule | Requires | Verdict |
| --- | --- | --- |
| **Each day's own line** | 85% | yes, whatever the setting is today |
| The last day's line | 80% | yes, and at 81% too |
| The setting of now, raised to 95 | 95% | no longer |

If the first 15 days are half in maintenance, they weigh half: 83.33%.

- The report gives it as `coverage_required_percent`, for each monitor, each team and
  the organization; for the last two over all their monitors' time, as
  `coverage_percent` is. `low_coverage` compares the exact figures, not the two
  percents, which are floored.
- With no eligible time nothing is required: `coverage_required_percent` is null,
  `low_coverage` stays true, and the note says there was no time to observe.
- A day not stored yet takes the setting of now: today, and yesterday until the hourly
  job stores it, soon after midnight UTC.
- After an upgrade the days already past are stored 31 a run, oldest first: 13 hourly runs
  for `PULSE_DAILY_ROLLUP_DAYS` (400) of them. Each run uses the setting it finds, so one
  changed in between applies to the days still waiting, for good.

### Known limits

- Days stored late (Pulse was down, or the runs after an upgrade) take the line of the
  moment they are stored, not of the day they were. Not the newest stored day's instead:
  after an outage that would drop a change made before it, and a day read live with the
  setting of now would change when it is stored.
- A stored day's line cannot be corrected: a setting that was wrong for a day stays in
  that day.
- One line for the whole installation.

### When to revisit

- An organization or a team needs its own line: the column already holds one per day,
  only its writer changes.

## Part 5: the report in pages

### Context

`GET /t/<slug>/reliability/` answered with every monitor and every team, and held a row
of figures for each monitor in each stretch of days with one target. Neither number has a
limit: targets change once a day at most, but an organization has as many monitors and
teams as it creates. In the API's container (512 MB, two processes) one report over 2,000
monitors, or two at once over 500, got a process killed, and with it the requests of every
other organization. Any member and any API key may ask for it.

A report must have a fixed bound on its memory and on its answer, and a large organization
must still get its report. No release has the route, so its shape is free to change now
and not after.

### Options

| Option | Gives | Costs |
| --- | --- | --- |
| **The organization's figures in one answer, its teams and its monitors each in pages; every sum made by Postgres** | memory and answer follow the page, whatever the organization has | three routes; reading everything takes several requests, each computing the days not stored yet again |
| Both lists in pages in one answer | one route | two `limit` and `offset` pairs, or one pair for two lists of different lengths |
| Refuse a report above a size | nothing to build | a large organization gets none |
| Few large reports at once, each as large as before | the same answer | one alone was enough to kill a process. Part 6 limits how many run at once, for their time |
| Smaller rows, the same answer | less memory | still grows without end |

### Decision

- `GET /t/<slug>/reliability/`: the period, the notes, the organization and
  `monitors_without_team`. `reliability/teams/` and `reliability/monitors/`: the two lists,
  by name then id, those without a name last. All three take the same `days`, `month` and
  `team`, and every member and API key reads them.
- **Postgres makes every sum** (`monitors/report_sums.py`): over the organization, over the
  teams of the page with all their monitors, and over each stretch. Python holds one page.
  The notes give the number of teams and monitors with low coverage and no longer name
  each.
- **The page of monitors is chosen before any figure is computed**, from the stored days and
  the interval periods: 0.7 s instead of 9.4 s for 10,000 monitors. A page of teams is not:
  which team a monitor's hour counts for is most of the work.
- **A page has 40 items at most** (20 unless asked), not the 100 of other lists. Its bound
  comes from the longest period, `days=90`: a target changes once a day, so an item has 90
  stretches at most, and a page 3,600. The largest page a test builds is 1.72 MB of teams
  and 1.46 MB of monitors; 100 items gave 4.2 MB. The line is 2,000,000 bytes: a proxy can
  hold such an answer whole, so a client that reads slowly does not keep an API process. The
  change that has the shipped proxy do so ([ADR 0053](0053-deployment-artefact.md)) draws the
  same line; until both are merged, the page is only small.
- **`low_coverage_monitors` names ten**, with their number beside it: twenty would take the
  largest page of teams over that line. All of them are in `reliability/monitors/?team=<id>`.
- **A mean stays exact.** Each monitor's share is divided to 50 decimals and their sum
  rounded to 40. Every target, percent and budget a mean is compared with has nine
  decimals at most, so one exactly on it stays on it: three monitors down a fifteenth of
  the time and one never down are exactly at 95%, and met.

Measured one request at a time in a 512 MB container with two processes, on a shared
development machine, `days=90`. The large organizations have a new target every day for each
monitor and team, and three days not stored yet; the ordinary ones one target each, and one
such day. Times over half a second hold that half second twice (part 6).

| | 100 monitors, 5 teams | 500, 20 teams | 2,000, 500 teams | 10,000, 500 teams |
| --- | --- | --- | --- | --- |
| The organization | 0.1 s | 0.3 s | 2.2 s | 9.1 s |
| 40 teams | 0.2 s | 1.1 s | 2.4 s, 1.44 MB | 10.1 s |
| 40 monitors | 0.2 s | 0.2 s | 0.4 s, 1.43 MB | 1.2 s |
| A month stored whole, the organization | 0.02 s | 0.03 s | 0.07 s | 0.3 s |

A process grew by 20 MB for a report. The container peaked at 382 MB, over all the bursts of
part 6.

The sums are held to a plain calculation in Python on random histories
(`tests/monitors/test_report_sums.py`): 12 in the suite, 400 once, 3,600 reports. The code
before pages gave the same on 600.

### Known limits

- Most of the time is the days not stored yet, computed for each request, twice for a page of
  teams with targets. A past month and `team=` have none or few of them.
- **The time follows the incidents of the period too**: each one's team is looked up, about
  3.8 microseconds. 20 monitors with a million incidents in 30 days take 4 s, and 7.7 s for
  the page of teams; 3.5 million do not finish in time. Every incident is in the period, so
  no index makes them fewer. The incidents of the organization and of each monitor are
  summed without the team: 0.03 s instead of 3.8 s for that sum, 0.2 s instead of 4.4 s for
  the page of monitors.
- Pages are read at different moments: a monitor renamed between two can be missed or seen
  twice, as in every list with `offset`.
- Postgres sorts the sums on disk above its `work_mem`: about 25 MB for 2,000 monitors.

### When to revisit

- An organization reads all its pages as a routine: an export computed once.
- Someone needs more than 40 items a page: `targets` then needs a route of its own.

## Part 6: how long a report may keep an API process

### Context

Part 5 bounds the memory of a report, not its time. An API process answers one request at a
time and there are two, so two long reports keep every other organization, and `/health`,
waiting. Two at a time from one key of an organization with 2,000 monitors kept `/health`
waiting for 1.2 s each time, twenty for 13 s; with 10,000 monitors two were enough for 7 s.
No limit stopped it: 120 requests a minute for a key are more than two processes can compute.

What must hold: whatever one organization asks, `/health` answers in a second or two; and the
report of an ordinary organization is not refused because of somebody else's.

### Options

| Option | Gives | Costs |
| --- | --- | --- |
| **Half a second in any process, then one of the places for long requests; a second in five for all the reports of an organization** | both hold; the places exist ([ADR 0010](0010-check-deadline.md), `core/places.py`) | a long report begins again in its place, half a second later; long reports, "check now" and slow lookups wait for each other |
| A place for every report | simpler | a "check now" that hangs refuses everybody's report |
| One report at a time for each organization | simpler | two organizations are enough; a page that asks for the three routes together is refused two of them |
| A pause after a refusal, as for lookups ([ADR 0015](0015-ssrf-guard.md)) | stops the next ones at once | does nothing about many reports of 0.4 s, which are never refused. The second in five covers both |
| Fewer requests a minute for these routes | one number | two are enough to do harm; the number that prevents it refuses ordinary use |
| Compute in a worker, the client asks for the result | the API never waits | a stored result with an end, another contract, and reports competing with checks |
| Store today's figures every few minutes | the cause of most of the time | a table kept current beside the checks, and figures that are minutes old: "When to revisit" |

### Decision

`monitors/report_time.py`, for all three routes:

1. A report may take **0.5 s in any process**, all its statements together. Postgres cancels
   the one that passes it.
2. Then it starts again **in one of the `WEB_CONCURRENCY` - 1 places** of `core/places.py`,
   one for each organization at most. With none free: 429, `long_reports_at_once`,
   `Retry-After: 5`, and a log line `long_report_refused`.
3. An organization's reports have **1 s of any process in each 5 s**, counted in Redis. Then
   each one goes to a place at once. Without Redis every report does.
4. In a place it has **20 s**, all its statements together, then 503 with `Retry-After: 60`.
   No statement is left running.

A place is a lock of the request's database session, given back after an answer, an error, a
cancelled statement or a client that left, and with the connection when the process is killed.

| Number | From |
| --- | --- |
| 0.5 s | what the lookups have. Organizations of 100 monitors take 0.2 s at most; of 500, only the page of teams is over it |
| 1 s in 5 s | two processes busy for half a second each; `/health` waits for no more than those. It is six reports of 100 monitors. 5 s is the `Retry-After` |
| 20 s | twice the longest measured, 9.4 s for 10,000 monitors. With the half second it stays under the 30 s gunicorn gives requests when it stops, and the 60 s after which it kills them |

Longest wait of `/health` in 10 to 12 s of requests without a pause, on the image with two
processes, and what the others met:

| Pages of 40 teams | 2 at once | 20 | 40 |
| --- | --- | --- | --- |
| 2,000 monitors | 0.6 s | 1.5 s | 1.4 s |
| 10,000 monitors | 0.6 s | 1.3 s | 1.5 s |
| Both organizations together | 0.5 s | 2.2 s | 2.5 s |
| 20 monitors, a million incidents | | 1.3 s | |
| 200 monitors, 0.4 s a page | | 1.3 s | 1.4 s |
| 2,000 monitors, during a "check now" that hangs | | | 0.8 s |

An organization of 100 monitors asked for its report all along: every one was answered, in
1.9 s at worst, 0.1 s with nobody else there.

### What a large organization meets

- **One long report at a time.** From about 500 monitors with days not stored yet, a page that
  asks for the three routes together gets one or two of them, and a 429 for the rest. Asking
  again after `Retry-After`, a client with 2,000 monitors that kept asking for all three got
  11 answers and 10 refusals in 25 s.
- A client that asks for one page after the other is refused only while the place is somebody
  else's: another organization's long report, 20 s at most, a slow lookup, 1.5 s, or a "check now", up to a minute when its target hangs.
- The pages of monitors, a past month and one team stay under the half second up to several
  thousand monitors, and need no place.

### Known limits

- With two processes there is one place. While a large organization reads its report, everybody
  else's "check now" is refused, and it can ask again as soon as it is answered. Scheduled
  checks are not affected.
- Several large organizations together have a second in five each: `/health` waited 2.5 s with
  two, and longer with more.
- With `WEB_CONCURRENCY=1` a long report stops the API until it ends, as a "check now" does.
- The place is given back before the answer is written: 1.4 MB of JSON, less than a tenth of a second.

### When to revisit

- `long_report_refused` with `place` `process` on most days: other requests are in the way.
  Raise `WEB_CONCURRENCY`, with 200 MiB of `PULSE_API_MEMORY` for each process.
- The same line with `organization`, or `check_now_refused` during somebody's reports, on most
  days; or 503s "took too long" while the hourly job is up to date: keep the figures of the
  days not stored yet instead of computing them for each request.

## Part 7: how much of an incident Pulse saw

2026-12-27. An incident ends when enough checks in a row pass. When Pulse stops checking
meanwhile, the incident goes on: an outage of 2 minutes whose next 20 checks were lost is stored
as 22 minutes. The times are right, they are when Pulse opened and ended it, but nothing said
that nobody was looking. The detail of an incident now does, in `unobserved_minutes`.

It is part 2's rule cut at the incident's two ends: its length, less the time its checks stand
for. A check in maintenance is an observation; an `invalid` one is not.

| Option | Gives | Costs |
| --- | --- | --- |
| Say it in the description only | nothing to build | 22 minutes still read as an outage of 22 |
| **Read it from the checks and the hourly sums, in the detail** (chosen) | right or null for every incident; nothing stored, so nothing to migrate or to keep in step | null for those older than a week or than the interval history |
| Store it when the incident ends | known for good, so the reliability report could add it up | a column, and a read of the checks in the transaction that ends an incident; incidents that ended before have none |
| End the incident at the first pass, or at the gap | shorter incidents | a guess: nobody knows when it ended |

**What is read.** Raw checks for the hours the incident begins and ends in, `check_hours` for the
whole hours between. So a long incident costs what a short one does: 7 to 12 ms on a 10 s monitor, for 28
minutes, 3 hours and 6 days (median of 31 runs, 60,000 raw checks).

**When it is null.** The figure is exact or absent, never a guess:

- fewer checks are left in those hours than were summed up: the prune has begun on them. It
  counts, and does not compare dates: the prune spares a few checks an open incident needs, and
  `PULSE_RAW_CHECK_DAYS` can have changed. The check that stands for the start of an hour can
  be a day older, so its hour counts too;
- it opened before the monitor's interval history began, at the upgrade from v0.2.0 (part 1), or
  the check that stands for its opening was made before. The history's first interval may not be the
  one those checks were made at: with it, 40 minutes checked on time every 5 minutes read as 31
  unobserved after a change to 60 s;
- an hour between has only an estimate of its time;
- there are whole hours between, and any hour of the organization that v0.2.0 summed up still waits
  for the hourly job. v0.2.0 wrote no row for an hour without a check, so the hours a daily
  monitor's check covers look like hours nobody watched, and only another monitor's row says that they
  wait. After an upgrade this lasts three hourly runs at most;
- more than a day of it is not summed up, because the hourly job stands still (below);
- the interval was changed several times inside one of its two hours, already folded;
- the hourly sums are gone, after 91 days.

**At most a day from raw checks.** While the hourly job runs, an hour or two of an incident is not summed
up. If it stands still, nothing else would end the reading. On a 10 s monitor, the shortest interval, a
day takes 30 ms and six days 178 ms (median of 21). A day lets the job miss a night's runs before the figure is
gone, for no more than a twentieth of a second of an API process.

Checked by two random-history tests against the plain-Python reading of part 2's rule. In the first the
history is whole: whole hours agree, a stretch cut anywhere adds up, and after the roll-up, the
prune and the fold the answer is the same or null. In the second v0.2.0 ran before, and again after a rollback:
after every hourly job the answer is right or null.

### When to revisit

- **Somebody wants it for older incidents, or in the report**: store it when the incident ends (the
  third option), from this same function.
