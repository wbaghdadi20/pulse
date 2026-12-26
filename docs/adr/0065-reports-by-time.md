# 65. Reports by time

- Status: accepted. Part 1, the interval history, built 2026-12-25. It only
  records: no figure reads it yet.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then
  contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft deletion),
  [ADR 0055](0055-reliability-reporting.md) (the reliability report; its part 1 is
  the model for this one), [ADR 0061](0061-deleted-organizations.md) (deleted
  organizations).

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
