# 59. The purge

- Status: accepted, built in parts:
  - part 1, what a purged monitor leaves behind for the reliability report: two
    tables, read by the report and forgotten at the daily figures' horizon. Nothing
    writes them yet (this release);
  - part 2, the purge of deleted monitors and destinations (the job, its switch,
    the dry run): the next pull requests;
  - part 3, the purge of deleted organizations and the hold on their slugs: after
    ticket 45 (deleting and restoring an organization).

  The ticket's choices (a daily job removing what is past its grace period, a
  monitor's daily figures kept with one summary per incident, owner-approved on
  2026-12-10) are the owner's. The engineering choices below are this ADR's.
- Builds on: [ADR 0024](0024-check-retention.md) (raw deletes, no signals),
  [ADR 0026](0026-schema-per-tenant.md) (one schema per organization),
  [ADR 0046](0046-destinations.md) (deleted destinations),
  [ADR 0048](0048-soft-deleted-monitors.md) (deleted monitors, `purge_after`),
  [ADR 0055](0055-reliability-reporting.md) (daily figures, the report).

## Part 1: what a purged monitor leaves behind

### Context

A deleted monitor is kept until its `purge_after` (ADR 0048); the purge then
removes it with its checks, hourly rows, incidents and alerts. The reliability
report (ADR 0055) reads a monitor's days from `check_days` and its team history
from `monitor_team_periods`, which have no foreign key and outlive the monitor.
It reads incidents from `incidents` and the name and deletion time from
`monitors`, which go with it. Without more, the report for a month a purged
monitor lived in would lose its incidents, and its name would be gone: past
figures would change. The ticket asks that they do not, and that nothing of the
monitor's name, URL, assertions, contact or incident causes remains.

### Options

#### What is kept of its incidents

| Option | Gives | Costs |
|---|---|---|
| **(a) A table of summaries, `incident_summaries`, one row per incident: its id, the monitor's id, kind, opening, end and how it ended** (chosen) | the report counts them as before; no cause text; `incidents` keeps its foreign key | a second table the report reads (one `UNION ALL`) |
| (b) Keep the `incidents` rows, cause blanked | no new table | their foreign key to `monitors` must go, on the largest incident table, and every reader of incidents learns that the monitor may be gone |
| (c) (a) with the team stored in the summary | the report would not read the team periods for them | a second rule for "the team at the opening"; the periods already give it (ADR 0055, part 3) |

#### What is kept of the monitor

| Option | Gives | Costs |
|---|---|---|
| **(a) `purged_monitors`: the monitor's id, its team at the purge, `deleted_at`, `purge_after`, `purged_at`** (chosen) | the report still shows when it was deleted; the operator can tell a purged id from an unknown one | one more table |
| (b) Nothing | no table | the report cannot tell a purged monitor's deletion time |

The kept rows use the original ids as primary keys: a second copy of one fails
loudly, and ids stay consistent after a restore from a dump. Neither table has a
foreign key. An incident's end and how it ended are required: the purge
summarizes an incident still open (only the previous release can leave one,
ADR 0048) as ended at the later of its opening and the monitor's deletion,
`monitor_deleted`, and one ended without a reason (the previous release) as
`recovered`, as `Incident.ending` reads it.

#### A purged monitor in the report

| Option | Gives | Costs |
|---|---|---|
| **(a) `name` null, `deleted_at` from `purged_monitors`, and one note saying that a monitor without a name was purged** (chosen) | no new field; a real monitor always has a name, so null cannot be mistaken | a client that shows names shows the id instead (the low-coverage note already does) |
| (b) A made-up name, "deleted monitor 12" | always a text | a value in a field people set; a monitor may really be called that |
| (c) A new `purged` field | explicit | an API addition that (a) already says |

#### How long the kept rows stay

| Option | Gives | Costs |
|---|---|---|
| **(a) Until the daily figures' horizon (`PULSE_DAILY_ROLLUP_DAYS`): a summary goes once it ended before the oldest day kept, a purged monitor once its deletion is before it** (chosen) | no row outlives the days it explains; one rule with the days | none: no period that can still be asked for reads them |
| (b) For good | nothing to run | rows that no report can read |

### Decision

The options marked chosen. Both tables are tenant tables in the `monitors` app,
with no foreign key: `purged_monitors` (`id` the monitor's, `team_id` null at
organization level, `deleted_at`, `purge_after`, `purged_at`) and
`incident_summaries` (`id` the incident's, `monitor_id`, `kind`, `opened_at`,
`resolved_at`, `closed_reason`; `kind` and `closed_reason` checked as
`incidents` checks them, both required; indexed on `resolved_at` for the period
filter and the horizon, and on `monitor_id`). They come with `monitors` 0035,
which only creates them: the previous release never reads them, and unapplying it
drops them (a purged monitor's incidents then leave the report).

The report reads incidents from `incidents UNION ALL incident_summaries`, with the
same join to the team periods, and names and deletion times from `monitors`, else
from `purged_monitors` (both read for the same ids, a `monitors` row winning): one
more query, always run, so the report answers in ten (with a team and days not
stored yet). The note "A monitor
shown without a name was purged after its deletion: its figures and incidents are
kept, its name is not." is added when one is in the answer.
`daily.forget_days()`, in the hourly job, deletes the summaries and purged
monitors before the horizon with the days.

### Known limits

- A purged monitor is shown by its id only: `name` null.
- Its team periods stay as the trigger wrote them until the horizon; the purge
  closes its open one (part 2).

### When to revisit

- Clients ask to see a purged monitor's name in old reports: keep the name in
  `purged_monitors` (an owner decision: the ticket keeps none).
- `PULSE_DAILY_ROLLUP_DAYS` is raised far beyond 400: the kept rows grow with it,
  still bounded by the deletions of the period.
