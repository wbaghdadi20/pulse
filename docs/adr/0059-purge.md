# 59. The purge

- Status: accepted, built in parts:
  - part 1, what a purged monitor leaves behind for the reliability report: two
    tables, read by the report and forgotten at the daily figures' horizon;
  - part 2, the purge of deleted monitors and destinations (the job, its switch,
    the dry run), amended 2026-12-16: their delivery history stays, stripped
    (section "Delivery history after a purge");
  - part 3, the purge of deleted organizations and the hold on their slugs: what a
    purged organization's row keeps, the operator's hold on a slug and the check
    that `public` holds no tenant table (section "Part 3");
  - part 4, the purge of deleted organizations and the release of their slugs,
    with requests, tasks and `migrate_all` safe against a schema dropped under
    them (section "Part 4").

  The choices settled before it (a daily job removing what is past its grace period, a
  monitor's daily figures kept with one summary per incident, owner-approved on
  2026-12-10) are the owner's. The engineering choices below are this ADR's.
- Builds on: [ADR 0024](0024-check-retention.md) (raw deletes, no signals),
  [ADR 0026](0026-schema-per-tenant.md) (one schema per organization),
  [ADR 0046](0046-destinations.md) (deleted destinations),
  [ADR 0048](0048-soft-deleted-monitors.md) (deleted monitors, `purge_after`),
  [ADR 0054](0054-delivery-per-destination.md) (deliveries, leases),
  [ADR 0055](0055-reliability-reporting.md) (daily figures, the report),
  [ADR 0063](0063-ping-delivery-log-and-manual-retry.md) (the delivery log).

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
- Its target versions outlive it too, until no day kept needs them
  ([ADR 0065](0065-reports-by-time.md)): ids, dates and percents only.
- So do its interval periods and `folded_hours`, the sums of those inside one hour:
  ids, dates, seconds and counts, nothing of what was monitored. No figure of it needs
  them any more, since the purge waits until its last day is stored. They stay only
  because one job deletes all of the history at the same horizon as the days.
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
| **(a) `orgs/purge.py` runs each organization and each step; each kind's step (`monitors/purge.py` `STEP`) lives in its app, named in `TENANT_STEPS` as a dotted path resolved when the purge runs** (chosen) | the rules of a kind stay with it, and `orgs` does not import the steps' modules (it imports other parts of `monitors`, as `orgs/services.py` already did) | a step is found by name, not by import: a typo fails at the first run, and the job test runs every step |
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

#### Deliveries in flight

Replaced on 2026-12-16 by the in-flight rule of "Delivery history after a purge":
the purge waits only for a delivery being sent under a lease that still holds, and
ends the others. The first version waited while any was `pending` or `sending`.

#### How the rows go

| Option | Gives | Costs |
|---|---|---|
| **(a) One raw DELETE per table (`core.db.delete_at_once`), children first: alerts, incidents (after their summaries are copied by one `INSERT ... SELECT`), checks, hourly rows, then the monitor** (chosen) | one statement per table whatever the size; no row read into the worker; no per-row signal (ADR 0024) | each table that may reference a monitor's rows must be listed: none other does (no foreign key to `monitors`, `incidents` or `alerts` elsewhere; notifications name the monitor only in `group_key`); a row missed would fail the deferred foreign key at commit and roll the purge back |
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

#### A destination deliveries still name

A delivery references its destination (`PROTECT`), and the delivery log is the
dead-letter record the owner asked never to drop silently (2026-12-10).

| Option | Gives | Costs |
|---|---|---|
| **(a) Empty it: `credentials_ciphertext` null, `key_id` blank, `secret_created_at` null, `config` `{}`, `purged_at` set; `name`, `type`, `scope` and `membership_id` stay. Deleted by the run after no delivery names it** (chosen) | the secret is gone at `purge_after`; the delivery log still names where each went | `ck_destination_credentials` admits an emptied row (`purged_at` set, no ciphertext, blank key id), and `ck_destination_purged` holds `purged_at` to deleted rows; an emptied row may stay for good, since deliveries of live monitors are never deleted |
| (b) Delete its deliveries with it | the row goes | delivery records dropped |
| (c) A placeholder ciphertext | no constraint change | a fake secret that `check_secrets` would count as unopenable |

`orgs.sealed` reads only rows whose ciphertext is not null, so `check_secrets`
and `reencrypt_secrets` skip emptied rows. The steps run monitors, then
destinations; the order changes nothing, since each strips only what is its own
and neither deletes a delivery ("Delivery history after a purge"). A delivery
worker holding the destination (it takes the destination, then the delivery)
makes the purge skip it until the next run; a delivery to it being sent under a
lease that still holds makes it wait. An ending owed to an emptied destination is
still recorded, `skipped` with `destination_deleted`.
Restore leaves out emptied rows (`deleted_restorable()`): a restore whose
statement began before `purge_after` and then waited on the purge's lock reads
the emptied row against that earlier clock, and would otherwise break
`ck_destination_purged` (a 500) instead of answering 404.
The constraint change comes with `notifications` 0007 (`purged_at`, nullable): the
previous release writes only rows that meet both rules; going back re-adds the
stricter rule and fails while an emptied row exists.

#### Audit

One `monitor.purged` entry per monitor, by the system, in the purge's
transaction: `deleted_at`, `purge_after`, `purged_at` and the row counts, never a
name, URL or address. One `destination.purged` entry per destination deleted or
emptied: `deleted_at`, `purge_after`, `purged_at`, `outcome` (`deleted` or
`emptied`) and the counts of its deliveries, never its name, URL, configuration or
address. Options: (b) log lines
only, which lose who removed what once logs rotate.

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
2. Lock the deliveries of its notifications (`group_key` `monitor:<id>`, from
   `monitors.alerting.group_key_for_monitor`, the one place the alerts and the
   purge both read it) `FOR NO KEY UPDATE` in id order: only non-key columns
   change, and the delivery workers take the same lock on a delivery, after its
   destination. Wait if its days are not stored or a delivery is being sent under
   a lease that still holds.
3. End its unfinished deliveries, copy its incidents into `incident_summaries`
   (part 1), insert `purged_monitors`, close its open team period.
4. Delete as above, strip its delivery history ("Delivery history after a
   purge"); write the audit entry.

Per destination (`notifications.purge`), the same first two steps on the
destination's row and its own deliveries (the destination first, as the delivery
workers lock it); then end its unfinished deliveries (`destination_deleted`),
strip them and their attempts, and delete or empty the row; then the audit entry.

One INFO line per object purged (kind, organization slug and public id, id, row
counts) or left waiting (with its reason), and one summary line (purged per kind,
waiting, failed, duration). The counts: `alerts`, `incidents`, `checks`, `hours`
deleted; `notifications_stripped`, `deliveries_stripped`, `attempts_stripped`;
`deliveries_ended` (pending or abandoned, now `skipped`); and, of those stripped,
`deliveries_failed` and `deliveries_expired`. A destination's: the same five
delivery counts. A failing object is logged with its traceback and its
transaction rolled back; the others go on; the task fails at the end naming each
(`monitor 12 in acme (<public id>)`). `manage.py purge` (`make purge`) runs the
same in the foreground and prints the summary; `manage.py purge_dry_run` (`make
purge-dry-run`) prints, per object, `purge_after`, what would happen (`purge`, or
`wait:` and why, a delivery in flight included; for a destination `delete` or
`empty`) and the same counts, with no lock
and no write.

Measured on a development laptop (Postgres on tmpfs, inside a test transaction):
one monitor with a week of checks every 30 s (20,160), 91 days of hourly rows
(2,184) and 50 incidents was purged in 20 to 26 ms.

### Known limits

- Audit entries (`monitor.created`, `monitor.updated`) keep a purged monitor's
  name, URL origin ([ADR 0044](0044-audit-log.md), amended 2026-12-25)
  and assertions, and a hand-opened incident's cause, until audit
  retention (ticket 60); the operator log keeps slugs and names.
- Purged rows stay in the dumps until `PULSE_BACKUP_KEEP_DAYS` and the off-site
  retention remove them; restoring a dump taken before a purge brings them back
  as deleted, and the next run removes them again.
- A purge waits, without limit, for the daily figures, and for a delivery being
  sent under its lease (minutes at most): a stopped hourly job delays every
  monitor's purge.
- No lock timeout and no batch limit: one monitor is one transaction. A DELETE
  waiting on the hourly roll-up's row lock waits for that transaction.
- Nothing can be restored after `purge_after`, purged or not.
- An emptied destination stays, by name, type and scope, while a delivery names
  it: until delivery retention (ticket 61), so for good until then. Its name can
  be sensitive ("CEO personal mail"); it is the documented exception to "no name
  remains", which is about monitors (the owner's decision, 2026-12-16).
- What a destination's purge removes is its row's secret and configuration, and
  its deliveries' text. Its audit entries (`destination.created`, `updated`,
  `deleted`, `restored`) keep its configuration (an email address; a webhook's or
  Slack's shown origin, team and channel ids) until audit
  retention (ticket 60). The same choice as for monitors (option (a): the audit
  log left alone, the limit stated); none of these is a credential.

### When to revisit

- A run takes over 10 minutes for one organization: batches, or a lock timeout.
- Audit retention (ticket 60) is built: revisit whether a purge also removes the
  monitor's and the destination's entries (asked of the owner).
- More than a few restores asked for after `purge_after` in a quarter: a longer
  grace period, or a way back.
- Ticket 49 (routes) or 37 (secret rotation) is built: its rule or columns join
  the steps.

  Since 2026-12-29 secret rotation is built ([ADR 0068](0068-secret-rotation.md)): its columns
  are in the table below. Routes are still to come.

## Amended 2026-12-16: delivery history after a purge

### Context

Part 2 first deleted a purged monitor's notifications and deliveries with it.
Ticket 36 and the owner's decision of 2026-12-10 keep failed deliveries until
retention or their organization's deletion: the delivery log is Pulse's record of
what was not sent (ADR 0063). A notification has no foreign key to its monitor,
only `group_key`, so it can outlive it. A notification is one per alert, shared
by every destination it went to (`uq_delivery_notification_destination`).

### Options

| Option | Gives | Costs |
|---|---|---|
| (a) Delete it with the monitor | nothing of the monitor stays | the record that an alert failed goes with the purge, against "failed deliveries are never silently dropped" (36) |
| (b) Keep it whole | the full record | keeps the name, URL and cause text the purge promises to remove |
| **(c) Keep it, stripped to an allowlist** (chosen) | the recorded outcome stays inspectable, without what may identify a client | ids and times of a purged monitor stay as long as the delivery history; a column added later must be classified |

### Decision

(c), the owner's decision (2026-12-16). The rule: deleting a resource does not
erase Pulse's record of whether it tried to notify someone and how that went.
A purge removes content, not history.

**What stays.** Every notification, delivery and attempt of the monitor, until
delivery retention (ticket 61) or its organization's deletion. A finished
delivery keeps its status, reason, attempt counts and times; every attempt keeps
its outcome, status code, times and duration. The purge does not reset their age.

**The allowlist** (`notifications/history.py` `CLEARED`; every other column is
kept, and a test fails on a column neither kept nor cleared):

| Table | Cleared | Kept |
|---|---|---|
| `notifications` | `payload` to `{}` (the body: name, cause, ids; `closed_by`: who deleted it) | ids, `kind`, `dedup_key` (`alert:<id>`), `ordering_key` (`incident:<id>`), `group_key` (`monitor:<id>`, where the delivery log reads "deleted monitor <id>" from), `sequence`, `closes`, times, `content_purged_at` |
| `deliveries` | `last_error` (may hold a relay's reply) | ids, status, `reason`, attempt counts, times, `last_status_code`; the lease is null, since none is being sent |
| `delivery_attempts` | `error`, `target_shown` | number, times, `outcome`, `status_code`, `duration_ms` |
| `destinations` (its own purge) | `credentials_ciphertext`, `key_id`, `secret_created_at`, `previous_secret_ciphertext`, `previous_key_id`, `previous_secret_valid_until` (ADR 0068), `config` (`notifications/purge.py` `EMPTIED`) | ids, `name`, `type`, `scope`, `membership_id`, `status`, `status_reason`, times, `purged_at`; its last test and health (`last_ping_*`, `last_outcome*`, `health_since`: codes, statuses and times, a refused mail's reply code only, ADR 0063) |

**The database's guards** (notifications 0005 adds the column, 0006 the checks,
`NOT VALID` then validated, each statement safe to run again after a stop):
`content_purged_at`, nullable (expand only, ADR 0041), with
`ck_notification_content_purged` (`content_purged_at IS NULL OR payload = '{}'`);
`ck_delivery_reason_code` (`reason` is `''` or a `Reason` code), so a kept reason
can never hold a receiver's words. `payload` and `reason` are `NOT NULL`, so
neither check passes on a null.

**Never sent again.** The purge sets `content_purged_at`. The claim ends a waiting
delivery of such a notification `skipped`, `monitor_deleted`, with no request; the
sweep (ADR 0062) leaves it out; the manual retry (ADR 0063) refuses it with 409
`content_purged`, after reading the notification again under its locks.

**A destination's purge** strips that destination's deliveries and their
attempts by the same allowlist and never touches a notification: a notification
is shared by every destination it went to, and the others' deliveries are still
sent, retried and resent as before. Its deliveries' retry stays a 404, as for any
deleted destination, before any `content_purged`. A monitor's purge and a
destination's, in either order, leave the same rows.

**Work in flight**, inside the monitor's (or the destination's) transaction,
after locking its deliveries:
- one `sending` under a lease that still holds: the monitor (or destination) is
  left for the next run, logged. The purge never strips what a worker holds with a
  valid lease;
- a `pending` one, or a `sending` one whose lease has passed, ends `skipped`,
  `monitor_deleted` or `destination_deleted`
  (`notifications.deliveries.end_unfinished`, the rule an organization's restore
  uses too; the wait and the counts are in `notifications.history`, shared by both
  steps): an attempt left open is closed `lease_lost` (its outcome unknown,
  neither a failure nor proof that nothing was sent). A late
  result from a worker whose lease passed is then ignored: `record` writes only to
  a row still `sending` with its token, and an attempt still open;
- right before the request, the worker reads once more (`deliveries.still_holds`):
  still `sending` with its token, the lease not passed on the database's clock,
  the notification not stripped, the destination neither deleted nor switched off
  ([ADR 0054](0054-delivery-per-destination.md), "Lock order"). If not, nothing is
  sent. For a destination, the worker then ends the delivery itself; otherwise
  nothing is recorded, as for a lost lease: the lease runs out and the next claim
  ends it.

In practice a purge rarely ends anything: a deletion already skips pending
openings, and an unsent "closed" expires after `PULSE_DELIVERY_MAX_AGE_HOURS`
(48 by default). A manual retry just before the purge is the realistic case.

### Consequences

- Pulse's recorded delivery outcomes and attempt history stay inspectable, in the
  delivery log, after the monitor is gone. They show what Pulse saw ("sent" is a
  2xx answer or the relay accepting the mail), not what the receiver did.
- The records are stripped, not anonymous: their ids and times can still be
  joined to other records, as a purged monitor's daily figures already can.
- A pending "closed" at the purge ends `skipped` rather than being retried, also
  when `PULSE_GRACE_DAYS` (at least 1) is shorter than
  `PULSE_DELIVERY_MAX_AGE_HOURS`.

### Known limits

- A request a worker already sent cannot be recalled. A worker that pauses between
  its last read and the request can still send once: Pulse holds no transaction
  across a network call, and claims nothing of the receiver.
- A result from a worker whose lease passed before the purge is not recorded, as
  for any lost lease.
- Until ticket 61, delivery history is kept without limit, stripped or not.
- Where a purged monitor's data can still be:

| Location | Today | After tickets 60 and 61 |
|---|---|---|
| Its own tables (checks, hours, incidents, alerts, the monitor) | removed at the purge | same |
| Delivery history | stripped at the purge, kept without limit | stripped, gone at delivery retention |
| Destination display names | kept while deliveries reference the row | same, bounded by delivery retention |
| Audit entries | kept, no retention yet | gone after audit retention |
| Backups | until `PULSE_BACKUP_KEEP_DAYS`; a restore brings purged rows back, and the next run removes them again | same |
| Alerts already delivered | outside Pulse | same |

### When to revisit

- A client contract or a regulation asks that delivery records go with the
  monitor: review the deletion policy.
- An organization's `deliveries` pass a few million rows before ticket 61 ships:
  delivery retention first, then whether stripped rows should go sooner.

## Part 3: what a purged organization keeps, and holding a slug

### Context

Ticket 48 purges a deleted organization past its `purge_after`: its schema is
dropped and its row kept with its ids, schema name and dates, and its slug held
`PULSE_SLUG_REUSE_DAYS` before it is released to anyone. An operator can hold a
slug for ever. Postgres skips a schema of `search_path` that does not exist, so a
statement still running in a dropped schema would read and write `public`'s table
of the same name if there were one. This part adds the columns, the checks that
keep a purged row cleared, the hold, and the check that `public` has no such table;
the purge of organizations and the release use them.

### Options

Why a slug is held, then released, and what stays on the row (settled before this record,
written down here on 2026-12-28):
- The hold: links and widgets that still say the slug would show a stranger's status.
- The release: a name is not kept from new customers for ever. The slug is then cleared
  whole, and no former slug is kept, since a slug can be personal data (`jane-doe`).
- The row keeps only what other rows and rules read: a name and other values may be
  personal data, and serve nothing once purged.
- Each row stores its own `slug_held_until`, so changing the setting never shortens a hold
  already given.
- Why 90 days by default isn't recorded.

Where the check that `public` holds no tenant table runs:
- (a) At the start of the API, the worker and beat, after the settings checks, and
  in `manage.py check --database default`; when the database does not answer, a
  warning and the start goes on. Gives: a process refuses to serve while a dropped
  schema could fall through to `public`. Costs: one query per gunicorn worker boot.
- (b) Only in `manage.py check --database default`. Gives: starts never read the
  database. Costs: nothing refuses a start; it relies on an operator running it.
- (c) At start, refusing also when the database does not answer. Gives: no start is
  unchecked. Costs: during a database restart, gunicorn stops instead of booting
  its next worker, and the settings checks' rule (they need no Postgres) is gone.

Whether the slug is nullable in the model or only in the database:
- (a) In the model too (`null=True`). Gives: the type says a row may have no slug,
  and mypy points at every reader. Costs: readers of live organizations say what
  they do with none (a log shows `""`, `str()` the public id).
- (b) Only in the database (`SeparateDatabaseAndState`). Gives: no reader changes.
  Costs: the model says NOT NULL over a column that holds nulls.

How a purged row is kept to what it may hold:
- (a) Check constraints (`ck_organization_purged`, `ck_organization_created_at`,
  `ck_organization_slug_released`) plus a test that every column is kept or listed in
  `orgs.purge.ORGANIZATION_CLEARED`. Gives: the database refuses a purge that leaves
  a name, a purge before `purge_after`, or a slug ended other than by its release
  (ADR 0003). Costs: a later cleared column is named in the constraint too.
- (b) The test alone. Gives: one list to change. Costs: a hand-written UPDATE or a
  restore can leave a purged row with a name.

### Decision

(a) each time.
- `organizations` gains `purged_at`, `slug_held_until` and `slug_released_at`; `slug`
  and `created_at` take nulls (orgs 0014, expand only: the previous release never
  writes the new columns and always writes a slug and a creation time). A purged
  row is deleted, past its `purge_after` at `purged_at`, holds a `slug_held_until`,
  and has no name, creation time, `deleted_by_id` or `delete_reason`; a slug is null
  exactly when it was released, and only a purged row is released. Released slugs
  never collide (`uq_organization_slug` ignores nulls). `Organization.save` refuses
  to give a released row a slug again, as it refuses any slug change.
- `make hold-slug SLUG=<slug> REASON="<why>" OPERATOR=<name>` sets `slug_held_until`
  to 9999-12-31 00:00 UTC (`HELD_FOR_EVER`) on the row that has the slug, active,
  deleted or purged, under the organization's row lock (FOR NO KEY UPDATE); writes
  `slug.held` {reason, slug_held_until_before} to the operator log and one INFO line.
  A malformed or reserved slug, or one no row has, is refused and nothing changes; a
  slug held for ever already changes nothing. `make slug-holds` lists every held,
  unreleased slug with its organization's state and until when.
- `pulse.E042` names each table, view or other relation of a tenant app's name in
  `public` and stops the start; `pulse.W005` says it could not look. The check is
  registered under Django's `database` tag and Pulse's `pulse_database`, run by
  `core.startup.check_database_at_start`, which closes its connection before the
  worker forks.

### Known limits

- A hold lives on its row: dropping an organization nobody joined
  (`make drop-unclaimed-organization`) removes the row and its hold.
- Lifting a hold for ever is not built (the ticket leaves it for later).
- `migrate_all` does not run the check; a direct `manage.py migrate` does (Django
  runs database checks there).

### When to revisit

- An organization's slug needs holding after it was dropped unclaimed: a hold on a
  name no row has (later in the ticket).
- A start is refused by `pulse.E042`: find which migration or person created the
  table, before dropping it.

## Part 4: purging a deleted organization, and releasing its slug

### Context

A deleted organization is kept, schema and all, until its `purge_after`
(ADR 0061). The ticket asks the daily job to drop its schema then, keep its row as
Part 3 describes with the slug held `PULSE_SLUG_REUSE_DAYS` (90), release the slug
once the hold is over, and make every process fail closed: Postgres skips a schema
of `search_path` that does not exist, so a statement still running in the dropped
schema looks for its table in `public`. With no tenant table there (Part 3) the
statement fails with "relation does not exist"; what Pulse answers then, and how a
migration and the purge stay apart, are this part's choices.

### Options

Where a request whose schema was dropped under it is answered:
- (a) `TenantMiddleware.process_exception`, which Django calls for every view's
  error under `/t/<slug>/`, DRF's included (DRF re-raises what its handler does not
  map). Gives: one place, the same 404 the middleware already gives an unknown
  slug, and the routing cache entry dropped with it. Costs: the one database error
  mapped outside `core/exception_handler.py`, which maps domain errors.
- (b) `core/exception_handler.py`. Gives: the usual place for a status. Costs: DRF
  views only; a database fault among domain errors.
- (c) Read the organization's row before every statement. Gives: no error at all.
  Costs: a query per statement.

What the purge does with an organization `migrate_all` is migrating:
- (a) Leave it for the next run (`Waiting`, "being migrated"). Gives: the purge
  never waits on a release. Costs: a day's delay when both meet.
- (b) Wait for the migration. Gives: purged the same night. Costs: one slow
  migration holds the whole run, and the lock wait needs its own bound.

The sign-up's first check of a slug whose hold is over but which the release has
not cleared yet:
- (a) Not held: the insert meets `uq_organization_slug`, which waits for a release
  in progress and then succeeds (or answers 409 if there is no release running, 503
  past `PULSE_SIGNUP_LOCK_TIMEOUT_MS`). Gives: the ticket's "waits for it, then
  succeeds". Costs: such a sign-up reaches the clone lock before it is refused.
- (b) Held until released. Gives: no change to the check. Costs: a sign-up during
  the release answers 409 for a slug free a moment later.

What is recorded of an organization's purge:
- (a) An operator event `organization.purged` (actor `purge`; `deleted_at`,
  `purge_after`, `purged_at`, `slug_held_until`, the memberships and invites
  deleted), in the purge's transaction. Gives: `make operator-log` says when and
  by what an organization's data went; its audit log went with its schema. Costs:
  the event copies the slug, as every operator event does (ADR 0044).
- (b) The INFO line only. Gives: no slug copied. Costs: nothing durable says what
  happened to a customer's data.

### Decision

(a) each time.
- `orgs.tasks.purge_deleted` purges deleted organizations first, oldest
  `purge_after` first, then releases the slugs whose hold is over, then runs the
  tenant steps in each active organization (Part 2). Each organization is one
  transaction: its row `FOR UPDATE SKIP LOCKED` while deleted, `purge_after` past
  and not purged, on the database clock (`clock_timestamp()`, as the restore reads
  it, so the two cannot both apply after the row lock); its schema must be
  `org_<id>` of its own id; `pg_try_advisory_xact_lock(ORGANIZATION_LOCK, id)`;
  no tenant table in `public` (`orgs.checks.tenant_tables_in_public`, read again
  before every drop: the start-time check of Part 3 does not see a table made
  since); `DROP SCHEMA IF EXISTS ... CASCADE`, its `schema_releases` row, its
  invites and memberships deleted; the row cleared (`ORGANIZATION_CLEARED`),
  `purged_at`, and `slug_held_until` the later of the one it had and now plus
  `PULSE_SLUG_REUSE_DAYS` (an operator's hold is never shortened, and changing the
  setting changes no hold given); the operator event; on commit, its status page
  dropped from the cache. A failure anywhere rolls all of it back; the run names
  it and goes on. A row another transaction holds (a restore being tried) waits
  for the next run, counted as waiting.
- The release is one statement, `UPDATE ... SET slug = NULL, slug_released_at`
  for every purged row whose `slug_held_until` has passed, returning public ids:
  one INFO line each, without the slug. Run twice, it changes nothing more.
  `PULSE_PURGE_ENABLED=false` releases nothing and logs what it would.
- `PULSE_SLUG_REUSE_DAYS`: 30 to 3,650 days (`pulse.E043`), counted from the purge.
- A request: an undefined-table error, then, read in `public`, no active
  organization with its schema or the schema gone (`orgs.lookup.gone_under`),
  answers the unknown slug's 404 and logs `request_stopped_organization_gone` at
  WARNING; any other error stays what it was, so a table missing from a live schema
  is still a 500. A task (`OrganizationTask`): the same test stops it with
  `task_stopped_organization_gone` at WARNING, returning nothing, so nothing
  retries it.
- `migrate_all` holds `pg_advisory_lock(ORGANIZATION_LOCK, id)` on its own lock
  connection while it migrates an organization, and reads whether it was purged
  only once it holds it. Its five-second lock timeout applies: a purge that holds
  the lock longer stops the run, which names the lock and is run again. Its
  preflight skips a schema dropped while it reads it, as it skips a missing one.
- The drop of an unclaimed organization (ADR 0049) drops its schema through the
  same `orgs.purge.drop_schema` (`org_<id>`, the lock tried, the public-tables
  check), in its own transaction, and is refused with `OrganizationsBusy` while
  `migrate_all` holds the lock. `migrate_all` skips an organization whose row is gone
  once it holds its lock.
- `make restore-tenant-undo` (ADR 0029) drops the schema a single-organization
  restore made. The backup service runs without Django and cannot import
  `orgs.purge`, so its SQL does the same, in its transaction, after Pulse's clone
  lock: `pg_try_advisory_xact_lock(ORGANIZATION_LOCK, id)`, refused with nothing
  changed while `migrate_all` holds it; then refused while `public` holds a
  relation named as one of the restored schema's tables (`django_migrations`
  aside, which every schema has); then `DROP SCHEMA`, its `schema_releases` row
  and the shared rows the restore added. `tests/orgs/test_backup_locks.py` holds
  the lock number and that reading of the tenant tables to Pulse's.
- `make restore-tenant` refuses an organization the running database has purged,
  naming its public id: bringing a kept row back to life from a dump is not
  specified (later in the ticket). A full restore brings back what the dump held;
  the next purge removes again what is past its `purge_after`
  (docs/RESTORE.md, step A11).

### Known limits

- A request or task already running in the schema when it is dropped stops at its
  next statement; what it committed before went with the schema. Those that start
  after the purge stop earlier, on ADR 0061's checks.
- A released slug's addresses (`/t/<slug>/...`, a widget, a bookmark) show its next
  holder: the hold exists so that they stop being followed first.
- The operator log keeps the slug of a purged organization, also after its
  release, until audit retention (ticket 60).
- Purged data stays in dumps until they expire (`PULSE_BACKUP_KEEP_DAYS` and the
  off-site retention).
- No lock timeout or batch: a large schema is dropped in one transaction, holding
  its tables' locks until the commit; `migrate_all` meeting it stops after five
  seconds.
- A full restore from a dump made before an organization's purge purges it again,
  and its slug's hold starts again from that purge: a slug released before the
  restore stays held up to `PULSE_SLUG_REUSE_DAYS` more (docs/RESTORE.md, A11).
  The dump does not hold the first purge's date to keep.
- Only `migrate_all` takes `ORGANIZATION_LOCK`. A plain `manage.py migrate` or
  `migrate_schemas` (django-tenants', which the runbooks use only with every
  process stopped: `make migrate-orgs-back`) does not; run while the purge drops
  the schema it migrates, its next statement could create a tenant table in
  `public`. The next drop and the next start refuse while it is there
  (`pulse.E042`): downtime and its removal, not another organization's rows.
  Refusing those commands was weighed and left: django-tenants is listed first in
  `INSTALLED_APPS`, so its `migrate` is the one Django runs, not an app's of the
  same name; test databases are built through `migrate`; and a lock taken inside
  django-tenants' per-schema run would wait on the one `migrate_all` holds on its
  own connection.

### When to revisit

- A restore of one purged organization is asked for: bringing the kept row back
  from the dump (the ticket's "later").
- `migrate_all` stopped by the purge's lock more than once a quarter: give it its
  own, longer wait for that lock.
- A plain `migrate` needed while the system runs (a hotfix migration of one
  schema), or `pulse.E042` found after one: give django-tenants' per-schema run the
  organization's lock, with `migrate_all` handing over its own.
- A slug held again by a restore wanted sooner: lifting a hold (later in the
  ticket).
- A WARNING `request_stopped_organization_gone` or `task_stopped_organization_gone`
  outside a purge's minute: a schema went missing some other way.
