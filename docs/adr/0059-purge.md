# 59. The purge

- Status: accepted, built in parts:
  - part 1, what a purged monitor leaves behind for the reliability report: two
    tables, read by the report and forgotten at the daily figures' horizon;
  - part 2, the purge of deleted monitors (the job, its switch, the dry run);
    destinations follow in the next pull request;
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

## Part 2: the purge of deleted monitors

### Context

Deleting a monitor promises it is removed once its grace period ends (ADR 0048);
until now nothing removed it. The ticket asks for a daily job that removes what is
past `purge_after` on the database's clock, can be switched off without a release,
says what it would do (a dry run), runs once on demand, and is safe to run twice or
twice at once; a failure in one object leaves the others to go on and the job
failing by its name.

### Options

#### Where the steps live

| Option | Gives | Costs |
|---|---|---|
| **(a) `orgs/purge.py` runs each organization and each step; each kind's step (`monitors/purge.py` `STEP`) lives in its app, named in `TENANT_STEPS` as a dotted path resolved when the purge runs** (chosen) | the shared app `orgs` imports no tenant app in its modules (only its commands do, as before); the rules of a kind stay with it | a step is found by name, not by import: a typo fails at the first run, and the job test runs every step |
| (b) `orgs/purge.py` imports `monitors` and `notifications` | plain imports | a shared app depending on tenant apps |
| (c) A setting listing the steps | operators could reorder | configuration nobody asked for |

A step has three functions: `due()` lists the ids past `purge_after`, oldest
first; `purge(pk)` does one object in its own transaction and answers purged (with
row counts), waiting (with a reason) or gone (restored, purged already, or held by
someone else); `preview(pk)` says what `purge` would do, without a lock or a
write, for the dry run.

#### Waiting for the monitor's days

| Option | Gives | Costs |
|---|---|---|
| **(a) Purge only once the daily figures are stored up to the day of the deletion (`daily.rolled_until()`), or once the deletion is older than the horizon; else wait for the next run** (chosen) | past reports never change: the days a purge would remove from `checks` and `check_hours` are in `check_days` first | a stopped hourly job delays every purge (DEBUGGING.md) |
| (b) Purge anyway | never waits | with `PULSE_GRACE_DAYS=1`, or the hourly job behind, the monitor's last days leave every report |
| (c) Store the missing days from the purge | never waits | a second writer of `check_days` |

#### Waiting for deliveries in flight

| Option | Gives | Costs |
|---|---|---|
| **(a) Lock the deliveries of the monitor's notifications (`group_key` `monitor:<id>`, from `monitors.alerting.group_key_for_monitor`, the one place the alerts and the purge both read it) in id order and wait while one is `pending` or `sending`** (chosen) | a closing notification is retried for up to `PULSE_DELIVERY_MAX_AGE_HOURS`, longer than a short grace period, and is never deleted under the worker sending it; the lock also stops a later resend from reopening one | a monitor can wait days, until its last delivery ends |
| (b) Delete them | never waits | an alert dropped while it is still being sent: the owner's "never silently dropped" (2026-12-10) |

#### How the rows go

| Option | Gives | Costs |
|---|---|---|
| **(a) One raw DELETE per table (`core.db.delete_at_once`), children first: alerts, delivery attempts, deliveries, notifications, incidents (after their summaries are copied by one `INSERT ... SELECT`), checks, hourly rows, then the monitor** (chosen) | one statement per table whatever the size; no row read into the worker; no per-row signal (ADR 0024) | each table that may reference a monitor's rows must be listed: none other does (no foreign key to `monitors`, `incidents`, `alerts`, `notifications` or `deliveries` elsewhere); a row missed would fail the deferred foreign key at commit and roll the purge back |
| (b) `QuerySet.delete()` | Django follows the cascades | reads every row into the worker and sends django-tenants' signals for each |

#### The switch, the clock, the schedule

- `PULSE_PURGE_ENABLED` (default `true`: deletion promises removal after the
  grace period). `false`: the job logs one line per object it would purge,
  changes nothing, and its summary says `purge off`. A start-time warning,
  `pulse.W004`, says so whenever it is off and `DJANGO_DEBUG` is not set: an
  operator who switched it off during an incident is reminded at every start.
  Options: (b) no warning, the switch forgotten for months; (c) an error, which
  would stop the start of a deployment that switched it off on purpose.
- Every condition reads the database's clock (`clock_timestamp()`, as restore
  does); `purged_at` too.
- Beat at 03:30 UTC, after the 02:00 backup and the 03:00 to 03:25 jobs; a hard
  time limit of an hour (a kill rolls back the object in progress; the next run
  takes it again). A lost beat message (broker down) is caught up the next day:
  each run lists everything due. The worker's stop grace stays at 80 s, below
  the hour: a stop or a deployment during a run kills it, which is safe for the
  same reasons (each object is its own transaction, the message is acknowledged
  early, the next night carries on), while an hour's grace on the container
  that runs the checks would hold every deployment up.

#### Audit

One `monitor.purged` entry per monitor, by the system, in the purge's
transaction: `deleted_at`, `purge_after`, `purged_at` and the row counts, never a
name, URL or address. Options: (b) log lines only, which lose who removed what
once logs rotate.

#### Routes (ticket 49)

The ticket says a route left pointing at a purged monitor, tag or destination is
set inactive (`target_purged`). Routes and tags do not exist yet; ticket 49 adds
that statement to the monitor and destination steps, in their transaction. No
empty hook is built ahead of it.

### Decision

The options marked chosen. `orgs.tasks.purge_deleted` (beat `purge-deleted`)
runs `orgs.purge.run()`: in each active organization, oldest first, each step
in `TENANT_STEPS` order, each due object in its own transaction. Per monitor:

1. Lock it `FOR UPDATE SKIP LOCKED`, still deleted and past `purge_after`; none:
   gone (a restore, a team deletion or another run holds it, or it is no longer
   due). A restore requires `purge_after` later than the clock and the purge not
   later, both under the row lock, so at most one of them applies.
2. Lock its deliveries `FOR UPDATE` in id order (the delivery workers lock a
   destination, then a delivery: the same order, monitor or destination first).
   Wait if its days are not stored or a delivery is still to be sent.
3. Copy its incidents into `incident_summaries` (part 1), insert
   `purged_monitors`, close its open team period.
4. Delete as above; write the audit entry.

One INFO line per object purged (kind, organization slug and public id, id, row
counts) or left waiting (with its reason), and one summary line (purged per kind,
waiting, failed, duration). A failing object is logged with its traceback and its
transaction rolled back; the others go on; the task fails at the end naming each
(`monitor 12 in acme (<public id>)`). `manage.py purge` (`make purge`) runs the
same in the foreground and prints the summary; `manage.py purge_dry_run` (`make
purge-dry-run`) prints, per object, `purge_after`, what would happen and the rows
it would remove, with no lock and no write.

Measured on a development laptop (Postgres on tmpfs, inside a test transaction):
one monitor with a week of checks every 30 s (20,160), 91 days of hourly rows
(2,184) and 50 incidents was purged in 20 to 26 ms.

### Known limits

- Audit entries (`monitor.created`, `monitor.updated`) keep a purged monitor's
  name, URL and assertions, and a hand-opened incident's cause, until audit
  retention (ticket 60); the operator log keeps slugs and names.
- Purged rows stay in the dumps until `PULSE_BACKUP_KEEP_DAYS` and the off-site
  retention remove them; restoring a dump taken before a purge brings them back
  as deleted, and the next run removes them again.
- A purge waits, without limit, for the daily figures and for deliveries in
  flight: a stopped hourly job delays every monitor's purge.
- No lock timeout and no batch limit: one monitor is one transaction. A DELETE
  waiting on the hourly roll-up's row lock waits for that transaction.
- Nothing can be restored after `purge_after`, purged or not.

### When to revisit

- A run takes over 10 minutes for one organization: batches, or a lock timeout.
- Audit retention (ticket 60) is built: revisit whether a purge also removes the
  monitor's entries (asked of the owner).
- More than a few restores asked for after `purge_after` in a quarter: a longer
  grace period, or a way back.
- Ticket 49 (routes) or 37 (secret rotation) is built: its rule or columns join
  the steps.
