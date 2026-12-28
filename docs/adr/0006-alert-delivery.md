# 6. Alerts: row first, queue on commit, at-least-once delivery

- Status: accepted, amended 2026-11-24 (Tenancy, "Background work per tenant"),
  2026-11-27 and 2026-12-14 (delivered per destination, [ADR 0054](0054-delivery-per-destination.md))
- Date: 2026-11-10 (D6)

## Context

Opening or resolving an incident must notify a receiver once, even though a
task can run more than once and the receiver can be down.

## Options for sending

1. **POST inside the request or check.** A slow receiver would slow every
   check, and a failed POST has nowhere to be retried from.
2. **Queue a task carrying the payload.** No record of what was sent or failed.
3. **Insert an `alerts` row, then queue a task with its id** (chosen).

## Options for retrying

1. **`autoretry_for` with `retry_backoff`.** Least code. The attempt count
   lives only in the task message.
2. **`self.retry()` by hand** (chosen). The count is a column, incremented
   before each attempt, so it survives a crash and decides when to stop.

## Decision

- `queue_alert` inserts the row in the same transaction as the incident change.
  `uq_alert_incident_kind` makes a second insert for the same event a no-op.
- The task is queued with `transaction.on_commit`, so a worker never receives
  an id whose row is not visible yet.
- `send_alert` stops unless the row is `pending`, then counts the attempt, POSTs,
  and marks it `sent`. On failure it retries after `2^n` seconds plus up to the
  same again of jitter, `PULSE_ALERT_MAX_ATTEMPTS` times, then marks `failed`.
- The body is serialised once and those bytes are signed (HMAC-SHA256) and sent.
  The receiver verifies over the raw bytes with `hmac.compare_digest`.
- The payload carries `alert_id`, the row's id, the same on every attempt. It is
  in the body, not a header, because only the body is signed. The catcher stores
  each id once and answers a repeat with 200, so the sender stops retrying.

> Replaced on 2026-12-14 by [ADR 0054](0054-delivery-per-destination.md): a delivery for each destination, claimed
> under a lease, in place of `send_alert`; receivers tell a repeat by the `webhook-id`
> header, not by `alert_id`.
>
> Replaced on 2026-12-28 by [ADR 0074](0074-standard-webhooks.md): the signature covers that
> header and the time too, not the body alone.

## Consequences

- Queued twice or run twice, an alert that was delivered is not sent again.
- At-least-once, not exactly-once: a timeout does not say whether the request or
  the answer was lost, so an attempt the receiver stored but answered too late is
  sent again. The receiver drops the repeat by its `alert_id`: delivered twice,
  stored once.
- The catcher keeps the ids in memory, like its inbox, so it forgets them on a
  restart and they are not shared between processes. A real receiver would use a
  unique constraint in the transaction that stores the alert.
- Two workers running `send_alert` for the same pending row at the same moment
  would both send, and the receiver would drop the second. Not observed; claiming
  the row with a conditional `UPDATE` before sending would avoid the request.
- If the broker is down at commit, or the worker dies mid-task, the row stays
  `pending`: the row and the message are two writes to two systems. The row is
  what makes this repairable: a periodic task that re-queues old pending rows
  closes the gap. Not built. Late acknowledgement would cover only the second
  case, an hour later: ADR 0021.

  > Built on 2026-12-15: [ADR 0062](0062-unsent-deliveries.md).
- Every delivery and failure is a row that can be queried.

## Amended 2026-11-24 (Tenancy, "Background work per tenant")

Each organization counts its alerts from 1, so Acme's alert 1 and Globex's alert 1
had the same `alert_id`: the catcher stored the first and answered the second as a
repeat, and Pulse marked both sent.

- Every payload carries `organization`, the slug of the organization the alert is
  from, derived from the schema it is sent in. The signature covers it with the
  rest of the body. It is in every payload, so a receiver needs no rule for one
  without it.
- A repeat is the same `(organization, alert_id)`. The catcher keeps one entry per
  pair. A payload whose `organization` is not a string, or whose `alert_id` is not
  an integer (`1`; not `1.0`, `"1"` or `true`), is stored every time.

  > Replaced on 2026-11-27 by [ADR 0033](0033-organization-identity-and-slug-lifecycle.md): told
  > apart by the organization's public id, not its slug (until ADR 0054, below).
- The task is queued with `orgs.tenancy.on_commit`, not `transaction.on_commit`:
  it queues from the schema the alert was written in (ADR 0026).

## Amended 2026-11-27: repeats told apart by organization_id, for now

The slug in the payload was derived from the schema name, and the catcher dropped a
repeat by `(organization, alert_id)`. Once a purged organization's slug can be given
to another ([ADR 0033](0033-organization-identity-and-slug-lifecycle.md)), a
receiver shared by both would drop the newcomer's first alerts as repeats of the old
one's.

- Every payload gains `organization_id`, the organization's public id (a random
  UUID that is never given to another organization), taken with the slug from the
  organization row the task reads when it starts. `organization` stays, the slug,
  for people reading the alert. The signature covers both, as it covers the body.
- **A temporary repeat rule**: receivers drop a repeat by `(organization_id,
  alert_id)`. The catcher keeps one entry per pair; a payload whose
  `organization_id` is not a string that reads as a UUID, or whose `alert_id` is not
  an integer (`true` included), is stored every time.

  > Replaced on 2026-12-14 by [ADR 0054](0054-delivery-per-destination.md): receivers drop a repeat by `webhook-id`.

Options for the repeat key until every delivery has an id of its own: keep
`(organization, alert_id)`, which breaks on the first reused slug; the integer id,
which tells a member how many organizations exist and repeats across installations
and database resets; the public id, chosen. What it costs: one more field in every
payload and a UUID to compare.

**When to revisit:** when "Delivery per destination" and "Signed time and payload
version" give every delivery its `delivery_id`, sent as `webhook-id`: receivers then
drop repeats by that, and this rule goes.

## Amended 2026-12-14: delivered per destination ([ADR 0054](0054-delivery-per-destination.md))

The row first and the unique `(incident, kind)` stay: an alert is still recorded
once, in the transaction that opens, resolves or closes its incident. What sends it
changes:

- The alert's notification is made in that same transaction, with a delivery per
  destination of the organization; the alert names it (`alerts.notification_id`).
  `send_alert`, its `status`, `attempts` and `sent_at`, and the single
  `PULSE_WEBHOOK_URL` go (the columns stay in the table one release).
- Two workers can no longer both send one alert: a delivery is claimed under a
  lease before each attempt, so the race in "Consequences" is closed.
- Since [ADR 0074](0074-standard-webhooks.md) the signature covers the id and the time
  too, not the body alone.
- Still at least once: a worker killed after the receiver stored the alert, and
  before the result was recorded, sends it again. Receivers drop a repeat by its
  `webhook-id` (the `delivery_id`), which replaces the `(organization_id,
  alert_id)` rule of the amendment of 2026-11-27.

When to revisit: ADR 0054's.

## Amended 2026-12-15: the sweep ([ADR 0062](0062-unsent-deliveries.md))

The periodic task in "Consequences" is built: every minute, in each organization, it
queues again a delivery whose message was lost (2 minutes past due, or a lease that
ran out). What can still be lost is what was never a row: a check missed while the
broker was down is not recreated.
