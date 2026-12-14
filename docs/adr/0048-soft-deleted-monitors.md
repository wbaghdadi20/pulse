# 48. Soft-deleted monitors: how an incident ends

- Status: accepted; part 1 built 2026-12-14 (how an incident ended, this file).
  Soft deletion and restore follow in their own pull requests and amend this
  record. The ticket's product rules (a deleted monitor closes its open incidents
  as "closed because the monitor was deleted", never as recovered) were accepted by
  the owner with the phase 2 plan on 2026-12-10; the engineering choices are this
  ADR's.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database
  holds), [ADR 0004](0004-incident-detection.md) (incident detection),
  [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then contract).

## Context

An incident had two states, open (`resolved_at` null) and resolved. Deleting a
monitor will end its open incidents without the service having recovered: the
outage did not end, monitoring did. A reader (the API, the status page, a webhook
receiver) must be able to tell the two endings apart, and the column that says so
must arrive without breaking the previous release, which keeps resolving
incidents while a release rolls and after a rollback.

## Options

### Where the ending is stored

- (a) A column `incidents.closed_reason`, `recovered` or `monitor_deleted`, null
  while open, with a check constraint. Chosen.
- (b) A second timestamp, `closed_at`, beside `resolved_at`. Two "ended" times
  for one row, and every reader learns which to read.
- (c) Derived from the monitor being deleted. Wrong after a restore: the incident
  stays closed by the deletion while the monitor is live again.

### Filling the ended incidents (expand rule, ADR 0041)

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

### The previous release on the new column

It ends incidents without writing `closed_reason`, during the roll and after a
rollback; such a row can only have recovered, since that release never ends one
by deletion. Every reader goes through `Incident.ending`: the stored reason, or
`recovered` when the row has ended without one, or none while open. The API
field is `closed_reason` (`source="ending"`).

### Two endings at once

Recovery and deletion could both end the same incident. Each is a conditional
UPDATE on `resolved_at IS NULL`: the first wins, the second changes nothing and
queues no alert. `resolve_incident` was an unconditional save before; two checks
that both read the incident open now end it once, with the first time.

## Decision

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

### The contract step, next release

Backfill once more (the previous release may have ended incidents meanwhile),
then add `ck_incident_ended_with_reason`, `(resolved_at IS NULL) = (closed_reason
IS NULL)`, and drop `ending`'s fallback.

## Known limits

- Until the contract step, incidents ended by the previous release have a null
  `closed_reason`; every answer shows them `recovered`.
- `resolved_at` is the end whatever the reason; `closed_reason` says how it ended.

## When to revisit

- The release after this one: the contract step above.
- A third way for an incident to end (closed by hand, say): a value in
  `IncidentClosedReason` and the constraint, and the README's webhook section.
