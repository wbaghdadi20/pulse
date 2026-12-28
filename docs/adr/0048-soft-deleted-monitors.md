# 48. Soft-deleted monitors

- Status: accepted. Part 1 built 2026-12-14 (how an incident ended). Part 2
  built 2026-12-14 (soft deletion: a deleted monitor is hidden, no longer
  checked, keeps its history until `purge_after`, and closes its open
  incidents). Part 3 built 2026-12-14 (the deleted list and restore).
  Amended 2026-12-15: the purge removes a monitor past `purge_after`
  ([ADR 0059](0059-purge.md)). Amended 2026-12-25: the grace period is 30 days.
  The product rules settled before it (deletion keeps everything for a grace period, frees
  the name at once, closes open incidents as "closed because the monitor was
  deleted", never as recovered, and tells the receiver once) were accepted by the
  owner with the phase 2 plan on 2026-12-10; the engineering choices are this
  ADR's.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0004](0004-incident-detection.md) (incident detection),
  [ADR 0026](0026-schema-per-tenant.md) (contact without a foreign key),
  [ADR 0035](0035-roles-in-two-scopes.md) (roles, the database clock),
  [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then contract),
  [ADR 0044](0044-audit-log.md) (audit entries).

## Part 1: how an incident ends

### Context

An incident had two states, open (`resolved_at` null) and resolved. Deleting a
monitor will end its open incidents without the service having recovered: the
outage did not end, monitoring did. A reader (the API, the status page, a webhook
receiver) must be able to tell the two endings apart, and the column that says so
must arrive without breaking the previous release, which keeps resolving
incidents while a release rolls and after a rollback.

### Options

#### What becomes of an incident open at the deletion

Settled before this record; its options were written down here on 2026-12-28.

- (a) It is closed with a reason of its own, and the receiver gets `incident.closed`.
  Chosen: the receiver ends its alert, and nothing reads it as a recovery.
- (b) It is closed and the receiver gets `incident.resolved`. A receiver or a report would
  count it as recovered.
- (c) It stays open. The receiver keeps an alert open for ever, for a monitor that no
  longer exists.

#### Where the ending is stored

- (a) A column `incidents.closed_reason`, `recovered` or `monitor_deleted`, null
  while open, with a check constraint. Chosen.
- (b) A second timestamp, `closed_at`, beside `resolved_at`. Two "ended" times
  for one row, and every reader learns which to read.
- (c) Derived from the monitor being deleted. Wrong after a restore: the incident
  stays closed by the deletion while the monitor is live again.

#### Filling the ended incidents (expand rule, ADR 0041)

- (a) In the migration that adds the column: one UPDATE inside its transaction
  holds an ACCESS EXCLUSIVE lock on `incidents` while the previous release is
  writing them.
- (b) A second migration, outside a transaction, 1,000 rows a batch, each batch
  its own transaction, each starting after the last id the one before set (a
  batch reads only its own rows). Chosen: the previous release waits on one
  batch's rows at most; rerun after a failure, it continues from the rows still
  null. Measured on Postgres 16 in a test container: about 4 to 6 s per million
  ended incidents, per schema.
- (c) No backfill: null means recovered for good, two meanings of null forever.

#### The previous release on the new column

It ends incidents without writing `closed_reason`, during the roll and after a
rollback; such a row can only have recovered, since that release never ends one
by deletion. Every reader goes through `Incident.ending`: the stored reason, or
`recovered` when the row has ended without one, or none while open. The API
field is `closed_reason` (`source="ending"`).

#### Two endings at once

Recovery and deletion could both end the same incident. Each is a conditional
UPDATE on `resolved_at IS NULL`: the first wins, the second changes nothing and
queues no alert. `resolve_incident` was an unconditional save before; two checks
that both read the incident open now end it once, with the first time.

### Decision

- `incidents.closed_reason` varchar(16), null; `ck_incident_closed_reason`:
  null, or `recovered`/`monitor_deleted` on an ended incident.
- 0025 adds the column and the constraint; 0026 backfills in batches
  (`atomic = False`), printing per schema how many it set; its way back does
  nothing, 0025's drops the column.
- `resolve_incident` writes `recovered`. Only the monitor deletion writes
  `monitor_deleted`.
- The incident API, the status page (JSON and `status/live`, which shows
  "monitoring removed" for `monitor_deleted`) and the webhook body carry
  `closed_reason`. The status page's cache key carries the release
  (`status:page:<release>`, ADR 0009 amended), so the new release never serves a
  page the previous one built without the field. `resolved_at` keeps its name:
  it is when the incident ended, whichever way (renaming it is a public API
  change).

#### The contract step, next release

Backfill once more (the previous release may have ended incidents meanwhile),
then add `ck_incident_ended_with_reason`, `(resolved_at IS NULL) = (closed_reason
IS NULL)`, and drop `ending`'s fallback.

### Known limits

- Until the contract step, incidents ended by the previous release have a null
  `closed_reason`; every answer shows them `recovered`.
- `resolved_at` is the end whatever the reason; `closed_reason` says how it ended.

### When to revisit

- The release after this one: the contract step above.
- A third way for an incident to end (closed by hand, say): a value in
  `IncidentClosedReason` and the constraint, and the README's webhook section.

## Part 2: soft deletion

### Context

`DELETE /t/<slug>/monitors/<id>/` removed the row, and the database cascade took
its checks, hourly rows, incidents and alerts with it: one click lost all
history, and an incident open at that moment never ended at the receiver. Now a
deletion sets `deleted_at` and `purge_after` and keeps everything; the purge
(ticket 48) removes the rows later, and restore (Part 3) brings a monitor back
before then.

### Options

#### How deleted monitors are left out of reads

| Option | Gives | Costs |
|---|---|---|
| **`Monitor.objects` filters `deleted_at IS NULL`; `Monitor.all_objects` is a plain manager** | the first manager is the default and every reverse manager's (`team.monitors`): the read function, the claim, `run_check`, the window re-read and the locks are right without a change | joins through `monitor__` are not filtered, so each that must leave deleted monitors out says so (the status page's three queries); `all_objects` only where a deleted monitor is wanted (team deletion, `contact_problems()`, restore and the purge later, tests) |
| A `.live()` queryset method at each call site | explicit | one forgotten call checks or shows a deleted monitor |

Not the base manager: `incident.monitor` and `select_related` still reach a
deleted monitor, which the closing alert needs. Chosen: the first.

#### The previous release on the new schema (roll window, one-release rollback)

It ignores `deleted_at`, so it would list, claim, check and alert on a deleted
monitor.

| Option | Gives | Costs |
|---|---|---|
| **Deletion also sets `next_check_at` to `NEVER_DUE` (9999-12-31)** | no release ever claims a deleted monitor, so no scheduled check runs on it | the previous release still lists a deleted monitor as live (API, a public one on the status page), hard-deletes it on DELETE, and cannot restore it (Known limits) |
| Two releases: readers that honour `deleted_at` first, soft deletion in the next | the previous release is right in every respect | a release cut between two pull requests of one ticket |
| Nothing | simplest | after a rollback every deleted monitor resumes checks and alerts |

Chosen: `NEVER_DUE`. Restore sets `next_check_at` to the database clock.

#### Which alerts a deletion stops and which it owes

Pulse has one receiver until destinations (ticket 33). An "opened" alert may
have reached the receiver once an attempt was counted, whatever came of it.

| Option | Gives | Costs |
|---|---|---|
| **A pending "opened" is `skipped`; each incident closed by the deletion gets one "closed" alert when its "opened" has at least one attempt, whatever its status; a pending ending is never skipped** | nobody told "broken" is left without an ending; nobody gets an ending for an "opened" never sent | a "closed" can follow an "opened" that the receiver never stored (it timed out after arriving or not) |
| Skip every pending alert (the ticket's words) | simple | skips a pending "resolved" of an earlier incident: the receiver keeps that alert open forever |
| Owe a "closed" only for an "opened" `sent` | no ending for a receiver that never answered | a receiver that stored a timed-out attempt keeps the alert open forever |

Chosen: the first. The race with an attempt in flight is closed by the attempt
count: `deliver` counts an attempt only `WHERE status = 'pending'` and sends
nothing when no row matched, and the deletion reads the "opened" alerts under
`FOR UPDATE`. So an "opened" either counted its attempt first (a "closed"
follows) or never goes out. `mark_failed` changes only a pending alert, so a
skipped one stays skipped. A skipped alert keeps no reason: deletion is its only
cause, and the log line says `monitor_deleted`; ticket 33's deliveries carry
the reason in a column.

The rule lives in one function, `alerting.close_alerts_of_deleted(monitor,
closed, actor)`, called once inside the deletion's transaction after the
incidents are closed. Ticket 33 rewrites its body with deliveries and keeps its
callers; `actor` is there for 33's text ("deleted by ...").

#### A team whose remaining monitors are all deleted

A deleted monitor still points at its team until the purge, and the team's
foreign key refuses the team's deletion.

| Option | Gives | Costs |
|---|---|---|
| **The team's deleted monitors move to organization level when the team is deleted, one `monitor.moved` audit entry each** | the team can be deleted; the monitors stay restorable, by the owner and admins | a lead of the deleted team cannot restore them |
| Refuse until the purge | the monitor keeps its team | a 409 counting monitors nobody sees, for up to `PULSE_GRACE_DAYS` |
| Delete them for good with the team | nothing left behind | breaks the grace period |

Chosen: the first. Deleting a team is an owner's or admin's act, and they keep
the right to restore at organization level; a refusal nobody can act on, or a
deletion that breaks the grace period, is worse. A team with a live monitor
answers 409 as before, counting live monitors only.

#### The grace period

`PULSE_GRACE_DAYS` (1 to 90, default 30 since 2026-12-25, 7 before, system check
`pulse.E034`) is the one grace period of every soft delete (destinations and
organizations use it too).
`purge_after` is stored on the row at deletion, so changing the setting never
shortens or extends what was already deleted. Destinations (ticket 32) adds the
same setting; whichever merges second drops its copy.

#### Nothing opens or ends on a deleted monitor

- `open_incident_for` locks the monitor row (`FOR NO KEY UPDATE` through
  `Monitor.objects`) before inserting: a deletion either commits first, and then
  nothing opens, or waits and closes the new incident.
- The window re-read returns no row once the monitor is deleted, and
  `check_monitor` saves nothing (`MonitorNotFound`: a check now answers 404, a
  scheduled check logs "monitor N was deleted before its check ran").
- Recovery and deletion are conditional UPDATEs on `resolved_at IS NULL` (part
  1): an incident ends once.

### Decision

- `monitors.deleted_at`, `monitors.purge_after`, null; `ck_monitor_deleted`: both
  null or both set. `uq_monitor_name` becomes a partial unique index (`WHERE
  deleted_at IS NULL`) of the same name: a deleted monitor's name is free at
  once, and the service still maps the name to 409. Postgres reports the index's
  name in the violation. Clones copy index names from the template, as for
  `uq_team_name`.
- `DELETE /t/<slug>/monitors/<id>/` keeps its statuses (404 unknown or already
  deleted, 403, 204). In one transaction: the monitor row locked; the role;
  `deleted_at` (database clock), `purge_after`, `next_check_at = NEVER_DUE`; its
  open incidents locked in id order and closed (`resolved_at = deleted_at`,
  `monitor_deleted`); `close_alerts_of_deleted`; one `monitor.deleted` audit
  entry with `deleted_at`, `purge_after` and the closed incidents' ids. After the
  commit, the status page is dropped if it was public and each "closed" alert is
  queued.
- `Alert.Kind.CLOSED` (`incident.closed` in the webhook body, `closed_reason:
  monitor_deleted`, `downtime_seconds` null: the outage did not end, monitoring
  did) and `Alert.Status.SKIPPED`.
- The status page leaves deleted monitors out of its uptime, open and recent
  incident queries; still five queries.
- Locks: monitor, then its open incidents, then the monitor's "opened" alerts
  (those of ended incidents too, for the skip; the alert rows only), each in id
  order; no organization or team lock. Team deletion keeps its order
  (organization, team) and then locks the team's deleted monitors in id order.

#### Migration 0027 and its way back

0027 adds the two columns and the check, and replaces the unique constraint with
the partial index of the same name (`RemoveConstraint` marked `# contract:`: the
previous release maps the same name to 409 and still finds every live
duplicate). `monitors` is small, so the index build's lock is brief. Back, the
full unique index returns and fails while a deleted monitor shares its name with
another: unapplying is for a planned stop, and the deleted duplicates are
renamed first (README, "Releases").

#### The rule for ending a membership

A deleted monitor's `contact_id` must still name an active member or be null, as
a live one's. The end of a membership clears the person as contact of deleted
monitors too, through `Monitor.all_objects` (built 2026-12-26, ADR 0014). `contact_problems()`
already reads every monitor.

### Known limits

- Under the previous release (the roll window, or after a one-release rollback),
  deleted monitors are listed as live, a public one is on the status page, its
  DELETE removes them for good and there is no restore. None is claimed, but a
  member can still act on one: check it now, open an incident by hand, or change
  its interval, which makes it due again. Such an incident opens and its
  "opened" alert goes out; this release never evaluates a deleted monitor, so
  that incident stays open and gets no closing alert.
- In the roll window, a previous-release worker that read an "opened" alert
  pending just before the deletion skipped it counts its attempt anyway and
  sends it; no "closed" is owed for it, so the receiver keeps it open.
- A check whose probe started before the deletion and re-read the monitor just
  before the deletion committed is saved after it: one more check row in the
  history. Its incident rules lock the monitor and find nothing live, so no
  incident opens or ends.
- Deleting a team while its last live monitor is being deleted can answer 409
  "This team has 1 monitor": the team deletion saw that monitor live. A retry
  succeeds.
- Until ticket 33: one receiver; a "closed" can arrive before an "opened" attempt
  that was in flight at the deletion; a skipped alert keeps no reason; a lost
  `send_alert` message leaves the "closed" alert pending. Since ticket 34, a lost
  delivery message is queued again by the sweep ([ADR 0062](0062-unsent-deliveries.md)).

  > Replaced on 2026-12-14 by [ADR 0054](0054-delivery-per-destination.md): alerts go to each destination in order, one at a
  > time for an incident, and a skipped delivery keeps its reason.
- A deleted monitor stays in the database until the daily purge after its
  `purge_after`, and in backups after that ([ADR 0059](0059-purge.md)): a URL that
  held a token is rotated, not deleted (SECURITY.md).
- A monitor whose team was deleted comes back at organization level.

### When to revisit

- A second soft-deleted kind reusing the managers (organizations, ticket 45, amend
  this record then).
- A customer asks for a grace period per organization.
- Restores asked for after `purge_after` more than a few times a quarter.

## Part 3: restore

### Context

A deletion keeps the monitor until `purge_after`; something must bring it back,
and show what can be brought back. A monitor deleted by mistake on Monday is
restored on Tuesday with its uptime, checks and incidents.

### Options

#### Who may restore

| Option | Gives | Costs |
|---|---|---|
| **`DELETE_MONITOR`, judged on the monitor's team at the restore** | whoever may delete may undo it; no new policy action, so the API key rules (`KEY_NEVER`, what keys may) stay as they are | a lead of a team deleted meanwhile cannot restore its monitors (Part 2) |
| A new `RESTORE_MONITOR` action | restore can be granted apart from deletion | a role table row and key rules for a distinction nobody asked for |

Chosen: the first.

#### Where the deleted monitors are listed

| Option | Gives | Costs |
|---|---|---|
| **A route of its own, `GET /monitors/deleted/`** | the monitor list keeps its meaning and its id-ordered `after` paging; the answer adds `deleted_at` and `purge_after` | one more route |
| `?deleted=true` on the monitor list | no new route | one list with two shapes; a script that forgets the filter's default sees a mix |

Chosen: the first. Newest deletion first (`-deleted_at, -id`), so only
`limit`/`offset` paging: `after` pages by id. Only those still restorable
(`purge_after` later than the database clock); `next_check_at` null in the
answer, since a deleted monitor is never due.

#### The incidents its deletion closed

| Option | Gives | Costs |
|---|---|---|
| **They stay closed (`monitor_deleted`); the next down checks open a new one** | what the receiver was told stays true; the incident and alert rules need nothing new | an outage across the deletion shows as two incidents |
| Reopen them | one incident for one outage | an incident would end twice, against Part 1's "ends once", and the receiver would need an "incident.reopened" |

Chosen: the first.

#### Which checks count toward a new incident after a restore

| Option | Gives | Costs |
|---|---|---|
| **Only checks made since the restore: `monitors.restored_at`, set by the restore, bounds the window the incident rules read** | a new incident needs `PULSE_FAIL_THRESHOLD` fresh failures, as for a new monitor; checks from days before cannot open one | one nullable column (migration 0028, expand only: the previous release never writes it, and adding it rewrites no row) |
| The window as it is | no column | failures from before the deletion count: a monitor deleted after two failures opens an incident at the first failure after its restore, days later |

Chosen: the first. Uptime and the check history still include the checks from
before the deletion. During a roll or after a rollback, the previous release's
workers ignore `restored_at` and judge a monitor restored then on the old window
(Known limits).

### Decision

- `POST /t/<slug>/monitors/<id>/restore/`, no body (one sent is ignored). In one
  transaction: the deleted monitor still before its `purge_after` locked
  (`FOR NO KEY UPDATE`, through `Monitor.all_objects`), else 404; the role on
  its team as it is now, else 403; `deleted_at` and `purge_after` cleared,
  `restored_at` and `next_check_at` set to the database clock, saved in a
  savepoint so the partial `uq_monitor_name` index answers 409 when a live
  monitor has its name; one `monitor.restored` audit entry with the three times
  before and after. After the commit, the status page is dropped if it is public.
  The answer is the monitor as `GET` shows it. Order: 404, 403, 409.
- A check in flight across a deletion and a restore re-reads `restored_at` with
  the maintenance window before it is judged, so its own time (from before the
  restore) leaves it out of the count.
- `GET /t/<slug>/monitors/deleted/` as above, through the same read as the
  monitor list (team, contact, latest check, open incident kinds in one query).
- Locks: the restore takes the monitor row only. A restore and a deletion of the
  same monitor, or two restores, queue on that row; the second finds the row no
  longer matches and answers 404. A team deletion and a restore queue on it too:
  restore first leaves a live monitor in the team (the team deletion answers
  409); team deletion first leaves it at organization level, judged there.
- `public_since` is kept: a restored public monitor shows the incidents it showed
  before, the closed one included.

### Known limits

- No restore under the previous release (Part 2, Known limits). A monitor
  restored by this release is judged by the previous release's workers, during a
  roll or after a rollback, on the window without the restore boundary: failures
  from before the deletion can open its next incident.
- After `purge_after` the monitor cannot be restored, even while the purge waits
  for its days or deliveries ([ADR 0059](0059-purge.md)): the promise is the grace
  period.

### When to revisit

- Customers ask to restore past `purge_after`, or to keep an incident open across
  a mistaken deletion.
- Restore is needed for a lead of a team that was deleted: a "former team" on the
  monitor, judged then.

## Amended 2026-12-25: a grace period of 30 days

With 7 days, a mistaken deletion noticed after a week could not be undone, only
looked up in a dump.

| Option | Gives | Costs |
|---|---|---|
| **30 days for monitors, destinations and organizations (chosen)** | a month to notice a mistake; still one setting | deleted data, a destination's sealed credentials included, stays in the database up to 30 days, and in dumps after that; a deleted organization's slug is taken about 120 days (30, then `PULSE_SLUG_REUSE_DAYS`) instead of 97; each release migrates up to 30 days of deleted organizations |
| 30 days for organizations, 7 for the rest | monitors' and destinations' data goes sooner | a second setting, with its check and docs, and two rules to remember |
| 7 days for everything, as before | the least data kept | a mistake noticed after a week cannot be undone |

The limits stay 1 to 90: an installation that must erase sooner sets fewer days.
Only the default moved. What was deleted before keeps the `purge_after` stored on it,
and a `.env` that says `PULSE_GRACE_DAYS=7` still gives 7. No release had the setting
before (v0.2.0 erases a deleted monitor at once).

The grace period is how long something can be restored, not how long raw checks or
backups are kept. It is now longer than `PULSE_RAW_CHECK_DAYS` (7), so a monitor
restored after a week has its hourly sums, daily figures and incidents but no raw
checks, and `latest_check` is null until its next check. Its hourly sums age as a live
monitor's do, 91 days from their hour. The table by kind of data:
[OPERATIONS.md, _What the grace period keeps_](../OPERATIONS.md#what-the-grace-period-keeps).

Known limit: the time a monitor was deleted counts as hours without checks in its
uptime window, while the reliability report has no row for the days stored
meanwhile ([ADR 0055](0055-reliability-reporting.md), part 2, Known limits). A longer
grace period lets that gap grow to 30 days.

When to revisit: a customer's contract or a privacy rule asks for deleted data to be
erased within a shorter time than an installation's setting allows for its other
customers (then a grace period per organization); or restores asked for after
`purge_after`, as above.
