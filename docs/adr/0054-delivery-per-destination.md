# 54. Delivery per destination: one machine, a lease per attempt, retried on its own

- Status: accepted; built in parts. The machine, the webhook's sending, the
  `deliveries` container, the 409 for open incidents and the catcher's inboxes on
  2026-12-14 (this change). Slack and email sending, and alerts moving from
  `PULSE_WEBHOOK_URL` to destinations, come next (section "Not done here"). The
  ticket's choices (at least once, a claim with a lease, a 30-minute retry window,
  pacing, a queue and a container of their own, sanitized reasons, the "resolved"
  rule) were accepted by the owner with the phase 2 plan on 2026-12-10; the
  engineering choices below are this ADR's.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database holds),
  [ADR 0006](0006-alert-delivery.md) (alerts at least once),
  [ADR 0015](0015-ssrf-guard.md) (the address guard),
  [ADR 0021](0021-early-ack-and-grace-period.md) (tasks acknowledged early),
  [ADR 0026](0026-schema-per-tenant.md) (tenant tables), [ADR 0034](0034-teams.md)
  and [ADR 0040](0040-invites-without-email.md) (the lock order),
  [ADR 0039](0039-limits-as-data-and-api-keys.md) (limits per organization),
  [ADR 0041](0041-releases-that-stay-compatible.md) (compatible releases),
  [ADR 0045](0045-outgoing-email.md) (mail), [ADR 0046](0046-destinations.md)
  (destinations).

## Context

Every alert goes to one URL, and the `alerts` row is both the event and its only
delivery (`status`, `attempts`, `sent_at`), so an alert can have one receiver, and
two workers handling one alert both send it (ADR 0006). Destinations (ADR 0046)
give each organization its own webhooks, Slack channels and mailboxes. Each must
get each alert, be retried on its own, never wait behind another, and never be
sent the same alert by two workers at once.

Terms: a **notification** is one event to announce (an incident opened); a
**delivery** is one notification to one destination; an **attempt** is one try of
a delivery.

## Decision

### Tables (tenant schema)

- `notifications`: `public_id` (the `event_id`), `kind`, `payload` (built once by
  the producer), `dedup_key` (unique: a producer's repeat creates nothing),
  `ordering_key` and `sequence` (the order within one incident), `closes` (true on
  the last of its ordering key), `group_key` (`monitor:<id>`), `occurred_at`.
- `deliveries`: `public_id` (the `delivery_id`, sent as `webhook-id`), the
  notification and the destination (`PROTECT`: soft deletion keeps the row), the
  notification's `ordering_key` and `sequence` (copied, so the order reads use one
  index),
  `status` (`pending`, `sending`, `sent`, `failed`, `expired`, `skipped`),
  `reason`, `attempts`, `cycle_attempts`, `cycle_started_at`, `next_attempt_at`,
  `lease_token`, `lease_expires_at`, `age_from`, `last_status_code`, `last_error`,
  `sent_at`. One per notification and destination
  (`uq_delivery_notification_destination`).
- `delivery_attempts`: one row per attempt, inserted when the delivery is claimed,
  its result written once: `outcome` (`sent`, `rejected`, `error`, `blocked`,
  `lease_lost`), `status_code`, `duration_ms`, `error`, `target_shown`.
- The database holds the rules (ADR 0003): a lease is a token and an expiry
  together, and `sending` always has one (`ck_delivery_lease`); `sent` and
  `sent_at` go together (`ck_delivery_sent`); every `failed`, `expired` or `skipped`
  delivery has a reason (`ck_delivery_reason`).
- Every `public_id` is a random UUID (v4) made when the row is inserted and never
  written again: every attempt, takeover and restart reads the stored one, so a
  receiver can drop repeats by it.

### Producing

`notifications.services.notify` (one notification, a pending delivery per
destination) and `notify_ending` (the last notification of an ordering key) run
inside the producer's transaction: the event and its deliveries commit together or
not at all. After the commit, each pending delivery is queued from the
organization's schema; a publish that fails is logged (`delivery_publish_failed`)
and swallowed, and the delivery stays pending.

**Whom an ending is owed to** (the ticket's "resolved" rule, one rule for
`incident.resolved` and `incident.closed`): every destination with a delivery of an
earlier notification of the same ordering key that counts as told, that is, with
at least one attempt, or still `pending` or `sending`. One deleted or inactive
since gets a `skipped` delivery saying so (`destination_deleted`,
`destination_inactive`); one whose URL changed is sent to the new one, since
credentials are read at each attempt. An earlier delivery skipped or expired before
any attempt is owed nothing. The rule is the machine's: the producer names no
destination for an ending.

### The claim

The ticket asks for one conditional `UPDATE ... RETURNING`. One statement cannot
tell "wait 2 s for pacing" from "not due" from "wait for the opening", nor lock
the destination before the delivery. Options: (a) one statement, as written, and
lose those answers; (b) a Redis lock per delivery: a second source of truth, and a
worker whose lock expired could still record; (c) one short transaction that takes
the locks below, decides on the database clock, then runs the conditional update
(chosen). The guarantee the ticket wants holds: the claim and its record are in
the database that holds the truth, and a worker whose lease ran out cannot record.

In order, in one transaction (`claim`), with lock waits bounded at 2 s (then tried
again 2 s later):

1. `pg_advisory_xact_lock(CLAIM_LOCK, <organization id>)`: claims of one
   organization run one at a time, so the pacing counts are exact. Options: the
   organization row `FOR UPDATE` (would also serialize member and invite changes,
   which have nothing to do with sending); no lock (two claims at once both see one
   `sending` and both start). The two-key form never meets `core.mail`'s one-key
   lock.
2. The destination `FOR SHARE`, then the delivery `FOR NO KEY UPDATE`.
3. Gone or ended: nothing. `pending` and not due, or `sending` with a live lease:
   nothing (the message with its countdown, or the holder, comes back).
4. `sending` with an expired lease: taken over. Its open attempt becomes
   `lease_lost`, the delivery `pending` again; past the retry window it ends
   `failed` (`retry_window_ended`, `last_error` `lease_lost`): a lost attempt is an
   attempt.
5. Older than `PULSE_DELIVERY_MAX_AGE_HOURS` from `age_from`: `expired`
   (`not_sent_in_time`), no attempt. The ticket leaves marking old deliveries
   `expired` to the sweep ("Unsent deliveries are sent"); the claim already reads
   the age, so one it meets ends here, and the sweep adds those no message
   reaches.
6. The destination deleted or inactive: `skipped` with that reason.
7. A delivery to the same destination with the same ordering key and a lower
   sequence still `pending` or `sending`: wait; it is queued when that one ends.
8. Pacing: another delivery to this destination in flight, or
   `concurrent_deliveries` (2) of the organization's: queued again in 2 s, not an
   attempt.
9. `deliveries_per_hour` (600) attempts started in the last hour: due when the
   oldest leaves the hour (`last_error` `rate_limited`), or `failed`
   (`rate_limited`) if that is past its retry window.
10. Otherwise `sending`, a new lease token, `attempts` and `cycle_attempts` up by
    one, the cycle's start set if unset, and the attempt row inserted.

The attempt runs after the claim commits, outside any transaction: no row lock
waits on a receiver.

### The lease and an attempt's time bound

`PULSE_DELIVERY_TIMEOUT_S` (T, 5 s, 1 to 30) bounds each network step of an
attempt. The task's hard time limit is 2T + 5 s and the lease 2T + 10 s, both
computed from T: as a second setting the lease could be set shorter than an
attempt and send twice. The ticket also asks for a total deadline of T per attempt.
ADR 0045 (D8) found no sound one for smtplib, and httpx's timeouts are per step
too. Options: (a) every step bounded by T, the whole attempt by the hard limit,
the lease outliving it (chosen, the rule ADR 0045 already follows); (b) `SIGALRM`
around `send`: exact, but signals inside library code, main thread only, and
billiard's own signals; (c) a thread closing the socket: needs httpx's and
smtplib's sockets mid-call. What the ticket's rule protects, no lease ending under
a running attempt, holds.

### Recording

`record` takes the destination `FOR SHARE`, then the delivery, only while it is
still `sending` under this attempt's token, and writes the attempt's result only
while it is unfinished. A result that comes after a takeover changes nothing
(`delivery_late_result_ignored`). Then:

- sent: `sent`, `sent_at`;
- blocked (the address judged private now): `failed`, `blocked_address`;
- final (a refusal retrying cannot change): `failed`, the strategy's reason;
- temporary, and the destination is now deleted or inactive: `skipped`;
- temporary, within the window: `pending`, due per the policy below, queued with
  that time;
- temporary, past the window: `failed`, `receiver_auth_refused` when the last
  answer was 401 or 403, else `retry_window_ended`.

When a delivery ends in any way, the pending deliveries waiting behind it in its
order (same destination and ordering key, a higher sequence) are queued. A failed,
expired or skipped predecessor does not block. Between incidents the order is the
queue's, not guaranteed.

### The retry policy (the ticket's options)

(a) Five attempts in about a minute, as before: shorter than an ordinary Slack
incident, SMTP greylisting (5 to 15 minutes) or a receiver's deploy. (b) A window of
30 minutes from the cycle's first attempt with capped backoff (chosen):
`PULSE_DELIVERY_RETRY_MINUTES`, 5 to 360. (c) Hours to days, as for invoices:
pages are stale after an hour. (d) A window per destination: one more thing to
choose and explain. Delays double from 15 s to 5 minutes, each drawn between half
and all of its value (equal jitter), about ten attempts in the window. A
`Retry-After` (seconds or an HTTP date) longer than the delay is waited for, up to
60 minutes, past the window's end too, once: the next failure ends it. Every other
retry is capped at the window's end, so the last attempt falls on it: a receiver
refusing for the whole window ends at 30 minutes, not up to 35. A system check
refuses a window longer than the age limit (`pulse.E036`).

### Which answers end at once (webhook)

2xx sent. A redirect (`redirect_refused`, never followed), 400, 405, 410, 413, 415
and 422 (`receiver_refused`) fail at once. Every other status is retried, 401, 403
and 404 included: a receiver answers them while its secret or route is being
changed. No answer (a timeout, a refused connection, a name that does not resolve)
is retried. Only the status and `Retry-After` are read; the body never is.

### What a message says

`notifications` imports nothing of `monitors`, yet an "opened" sent after its
incident ended must say how it ended. Options: (a) the producing app registers a
renderer per kind at start, which reads the current state at each attempt
(chosen); (b) every wording built once in the payload: cannot say how an incident
ended, which is not known yet; (c) `notifications` imports `monitors`: breaks ADR
0046's boundary. A kind without a renderer says its payload (`body`, `line`,
`subject`, `text`). An attempt more than 2 minutes after the event says so in the
line and the text ("Sent 7 minutes after the event."); a webhook body is left as it
is.

### Pacing, the queue and the container

One attempt at a time per destination, `concurrent_deliveries` (2) per
organization: a slow or hanging receiver holds one process, an organization two,
and Slack's limit of about one message a second per webhook is kept without a
counter. Every task of `notifications.tasks` goes to the queue `deliveries`
(`CELERY_TASK_ROUTES`), which only the `deliveries` container consumes. Options:
(a) a queue and a worker of their own (chosen): checks can no longer hold the
processes alerts need; the cost is one more container and four database
connections; (b) priorities in one queue: Redis only emulates them, and an urgent
alert still waits for a process a check holds; (c) more processes for `worker`:
moves the limit without removing it. Four processes make at least 48 attempts a
minute when every receiver hangs to the timeout. `deliveries` runs the `pulse`
image, with `worker`'s health check, restart policy and an 80 s stop grace period
(above the hard limit's most, 65 s); its memory limit is `PULSE_DELIVERIES_MEMORY`
(768m: four idle processes measured about 570 MiB). It is on the default network
only: nothing it sends goes to a monitored target.

### Lock order

After the organization-level locks of ADRs 0034 and 0040 (no service here takes
the organization row): **the organization's claim lock, then the destination row,
then delivery rows, then attempt rows**. The claim and the record take the
destination before the delivery; `change_destination` and `delete_destination`
take the destination (`FOR NO KEY UPDATE`), then update its deliveries. `FOR SHARE`
conflicts with `FOR NO KEY UPDATE`, so a claim and a destination change wait for
each other: no attempt starts after a switch-off or a deletion commits, and one
that started first finishes and is recorded. Producers lock no destination: their
foreign key checks take `KEY SHARE`, which conflicts with neither.

### A destination with open incidents

Open: the destination was told (counted as above) a notification that does not
close its ordering key, and no closing notification of that key exists yet.
Changing its URL or address, or deleting it, answers 409 `open_incidents` with
`count` unless the request carries `?confirm=true`: both change who hears that the
incident ended. Deleting it, or setting it `inactive`, skips its pending deliveries
in the same transaction (`destination_deleted`, `destination_inactive`), endings
included; restoring or reactivating it brings none back. `ConflictError` gains an
optional `code` and values, added to the body by the one error mapping; every other
409 is unchanged.

### Reasons and what is kept

`reason` is a code from `notifications.models.Reason`; an attempt's `error` is a
code (`timeout`, `connection_refused`, `connection_error`, `name_not_resolved`,
`blocked_address`, `cannot_decrypt`, `send_failed`, `lease_lost`) or the HTTP
status. Never a URL,
a body, a header, an address or a secret, in the rows or the log lines, which carry
ids, the type, the outcome and the reason. Credentials are decrypted in the worker,
for one attempt; credentials no key opens end the delivery `failed`
(`cannot_decrypt`) at once, with nothing sent and nothing retried. A fault in Pulse
while sending (an exception the strategy did not turn into an outcome) ends it
`failed` (`send_failed`) the same way, and the `delivery_send_failed` line names the
exception's type, never its text, which can hold the URL: a bug repeats on every
attempt, and an attempt left `sending` would hold back what follows it. A
`Retry-After` is read as ASCII digits (12 at most) or an HTTP date; anything else is
ignored.

### At least once

Receivers may see a repeat: a worker killed after sending and before recording, a
lease taken over, a manual retry later. Every repeat carries the same `webhook-id`;
receivers drop repeats by it (README).

## Not done here

- Slack's and email's sending (their strategies refuse until then; nothing produces
  a notification yet), and `core.mail` taking a delivery's id as its
  `Message-ID`.
- Alerts through destinations: `monitors` producing notifications, the incident
  renderers, `alerts` losing its delivery columns, `PULSE_WEBHOOK_URL`,
  `PULSE_WEBHOOK_SECRET`, `PULSE_ALERT_MAX_ATTEMPTS` and `PULSE_WEBHOOK_TIMEOUT_S`
  going, `make seed`'s destinations. Until then alerts go to `PULSE_WEBHOOK_URL`,
  and no notification is made.
- Queuing again what was never queued, and expiring what no message reaches
  ("Unsent deliveries are sent"); timestamped signatures and the body's ids
  ("Signed time and payload version"); ping, the delivery log and manual retry;
  routes; the fallback; purging deliveries.

## Consequences

- One more container and four more database connections (README's sum).
- A slow receiver costs one process for up to 2T + 5 s; the organization's other
  deliveries and every other organization's keep moving.
- Every attempt is a row: 600 an hour at most per organization until the purge
  removes old ones.

## Known limits

- At least once: a receiver may get a repeat, and Slack shows one twice.
- Until the sweep: a lost queue message (broker down at the commit, Redis emptied)
  leaves its delivery `pending`, and deliveries no message reaches are never marked
  `expired`.
- An attempt's wall-clock bound is the task's hard limit (2T + 5 s, 65 s at most),
  not T: a receiver that trickles bytes costs one killed process.
- Until the sweep: a delivery whose task dies after the claim (killed at the hard
  limit, out of memory, the container stopped mid-attempt), or whose result cannot
  be recorded (Postgres restarting mid-attempt, so `record` raises), stays `sending`
  past its lease. Its message is gone (no Celery retry, acknowledged early), and a takeover
  happens only when a message for it arrives, so nothing takes it over. Its ordering
  key's later deliveries to that destination wait behind it: an incident's ending is
  held back for that destination, not only delayed. The sweep, "Unsent deliveries
  are sent", takes it over (first attempt `lease_lost`).
- `DELETE /destinations/<id>/` answers 404 for an unknown destination before it
  reads `?confirm`, as every route answers the object before the input.
- An organization sends at most 2 deliveries at once, one per destination: a burst
  to many destinations is sent in turn, each claim refused for pacing tried again
  2 s later.
- Order holds within one ordering key and destination only.
- "Sent" means the receiver or relay accepted it; a later bounce is not seen.
- An ending can reach a receiver that did not keep its opening (an attempt it
  answered with an error still counts as told).
- A destination's 409 counts open incidents at the request: one opening right
  after a confirmed change uses the new address.

## When to revisit

- The delivery log shows deliveries that failed at the end of the window and were
  sent by a manual retry within the next hour more than a few times a month: a
  longer window, or one per destination.
- `deliveries` is measured as a bottleneck (queue depth, claims refused for pacing,
  claim lock waits): more processes, or pacing per destination only.
- A customer needs more than 2 deliveries of one organization at once: raise
  `concurrent_deliveries` for it once limits are stored per organization.
- A paging channel is needed (one more strategy), or the sweep, the delivery log,
  routes and the fallback are built: each reads this machine as it is.
