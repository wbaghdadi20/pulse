# 65. Reports by time

- Status: accepted. Part 1, the interval history, built 2026-12-25; part 3, dated
  targets, its recording built 2026-12-26. Both only record: no figure and no
  verdict reads them yet. Part 2, figures by time, is not built.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then
  contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft deletion),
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

### Known limits

- Until the report reads the versions, the target last set judges every period
  (ADR 0060, part 2).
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

### When to revisit

- A release writes a target without this code, or targets are changed in SQL as a
  routine: a trigger becomes the writer, as in part 1.
- `uq_monitor_target_version` or `uq_team_target_version` ever refuses a change: a
  writer does not hold the row's lock.
- Reports in an organization's own time zone are wanted: a day is then no longer a
  UTC day, for the targets and for `check_days`.
