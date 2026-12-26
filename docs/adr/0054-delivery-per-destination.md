# 54. Delivery per destination: one machine, a lease per attempt, retried on its own

- Status: accepted; built in parts. The machine, the webhook's sending, the
  `deliveries` container, the 409 for open incidents and the catcher's inboxes on
  2026-12-14; Slack and email sending the same day (section "Slack and
  email"); alerts through destinations, retiring `PULSE_WEBHOOK_URL`, the same
  day (section "Alerts through destinations"). The
  choices settled before it (at least once, a claim with a lease, a 30-minute retry window,
  pacing, a queue and a container of their own, sanitized reasons, the "resolved"
  rule) were accepted by the owner with the phase 2 plan on 2026-12-10; the
  engineering choices below are this ADR's. Amended 2026-12-27: Pulse says when an
  organization has no active destination.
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

Two reasons settled before this record, written down here on 2026-12-28. An attempt's row is
inserted at the claim, not after the answer, so that a crash still leaves a trace of an
attempt the receiver may have got. The `webhook-id` is the delivery's, not the
notification's, because two destinations can lead to one receiver, and each delivery is one
of its own.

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
3. Gone or ended: nothing. `sending` with a live lease: nothing (the holder comes
   back). `pending` and not due: queued again with a countdown, the time left to
   its `next_attempt_at` on the database's clock and at least `AGAIN_IN_S` (2 s),
   with a `delivery_not_due` line. Celery runs an ETA message a few milliseconds
   early, and a worker whose clock is ahead of the database's runs it early by that
   much; a message refused for that and not queued again would leave the delivery
   `pending` for ever. A countdown, not an absolute time: Celery turns it into a
   time on the clock of the worker that publishes it, so a worker ahead by any
   amount waits the time left instead of running the message again at once. A
   repeat queued this way finds the delivery in flight, ended or not due, so an
   extra message costs a claim each time the delivery comes due, and at most one
   every 2 s, until it ends (amended 2026-12-15) or waits for more than 5 minutes: a
   message that far from the due time is not queued again (amended 2026-12-28, _Copies
   of a message_).
4. `sending` with an expired lease: taken over. Its open attempt becomes
   `lease_lost`, the delivery `pending` again; past the retry window it ends
   `failed` (`retry_window_ended`, `last_error` `lease_lost`): a lost attempt is an
   attempt.
   > Amended on 2026-12-28 (_A worker's death ends no alert_, below): past the window it
   > is tried again too, and only the 20th dead worker of a cycle ends it.

5. Older than `PULSE_DELIVERY_MAX_AGE_HOURS` from `age_from`: `expired`
   (`not_sent_in_time`), with no further attempt. A delivery no message reaches is
   queued by the sweep ([ADR 0062](0062-unsent-deliveries.md)), and its claim ends it
   here: no sweep writes a delivery's state.
6. The destination deleted or inactive: `skipped` with that reason.
7. A delivery to the same destination with the same ordering key and a lower
   sequence still `pending` or `sending`: wait; it is queued when that one ends.
8. Pacing: another delivery to this destination in flight, or
   `concurrent_deliveries` (2) of the organization's: queued again in 2 s, not an
   attempt; its `next_attempt_at` set to the claim's time, so the sweep sees a
   message on its way ([ADR 0062](0062-unsent-deliveries.md) D9).
9. `deliveries_per_hour` (600) attempts started in the last hour: due when the
   oldest leaves the hour (`last_error` `rate_limited`), past its retry window too
   (amended 2026-12-27, _The hourly limit delays, it never ends a delivery_).
10. A mail, and the installation's minute or the organization's hour of mails is full:
    due when its own place frees, past its retry window too, nothing counted as tried
    (added 2026-12-27, _The mail limits delay, they never end a delivery_).
11. Otherwise `sending`, a new lease token, `attempts` and `cycle_attempts` up by
    one, the cycle's start set if unset, and the attempt row inserted.

The attempt runs after the claim commits, outside any transaction: no row lock
waits on a receiver.

### The lease and an attempt's time bound

`PULSE_DELIVERY_TIMEOUT_S` (T, 5 s, 1 to 30) bounds each network step of an
attempt. The hard time limit counts each step at its bound, plus 5 s: 2T + 5 s for
a webhook or Slack (connect, then the answer); for a mail, 13 SMTP reads
(connect, banner, EHLO, STARTTLS, the handshake, EHLO, AUTH's challenge and its
answer, MAIL, RCPT, DATA, the end of the message, QUIT), each bounded by T and never
more than every other mail's 10 s (`core.mail.MAIL_TIMEOUT_S`): 70 s at the default
T, 135 s at most, so a slow relay that answers is never killed. Each message
carries its delivery's limit (`time_limit`), a mail's when the delivery cannot be
read, and the lease is the limit the worker enforces (the message's, else the
task's) + 5 s, never the type's: a lease shorter than the attempt could send twice; both are computed from T: as a second setting the lease could be set shorter than an
attempt and send twice. The ticket also asks for a total deadline of T per attempt.
ADR 0045 (D8) found no sound one for smtplib, and httpx's timeouts are per step
too. Options: (a) every step bounded by T, the whole attempt by the hard limit,
the lease outliving it (chosen, the rule ADR 0045 already follows); (b) `SIGALRM`
around `send`: exact, but signals inside library code, main thread only, and
billiard's own signals; (c) a thread closing the socket: needs httpx's and
smtplib's sockets mid-call. What the ticket's rule protects, no lease ending under
a running attempt, holds.

### Recording

`record` takes the destination `FOR NO KEY UPDATE` (it writes the destination's
health, ADR 0063), then the delivery, only while it is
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

### A connection to Postgres lost during an attempt

Added 2026-12-28. Until then a connection lost while the message was built or a mail's
place reserved ended the alert at once (`failed`, `send_failed`), as a bug does; lost in
any other step it left the delivery to its lease, and the last try of the window ended
`failed` without a request, or as failed when the receiver had taken it.

| Lost while | Now |
|---|---|
| claiming | the claim rolls back: `pending`, queued again by the sweep. When only the answer to its `COMMIT` was lost, the claim stands: `sending`, with no request made, until its lease ends; then as under "What is left", below |
| building the message, or reading the delivery again before the request | an attempt, `send_failed`, tried again: nothing was sent |
| reserving a mail's place | an attempt, `relay_unavailable`, tried again: the relay was not asked ([ADR 0045](0045-outgoing-email.md)) |
| recording a mail's own row | the relay's answer stands; the row stays `sending` if a second try fails too |
| recording the result | recorded on a new connection, at once, then after 1, 2 and 4 s |

"Tried again" is never the last try: past the window, within 5 minutes. Run for each step
with the session ended by Postgres, with its socket shut, with a real restart of the
container and with a network that carried nothing for 8 s: no alert ended.

Why those pauses: Postgres 16 in Docker took connections again 1.0 to 3.3 s after it
dropped them (7 runs on a laptop: three restarts, two kills of the container, two of a
session's process), and a webhook's hard limit is 15 s by default. Recording twice changes
nothing: the first one took the lease.

| Option | Gives | Costs |
|---|---|---|
| Leave it to the lease | nothing new | 20 s to 3 minutes late, a repeat when the receiver had it, and the window's last try ends the alert |
| **Record again on a new connection (chosen)** | a restart is not noticed | a process held up to 7 s, and the time each new connection takes, while Postgres is away |
| Until Postgres is back | any outage | the worker is killed at the hard limit first |

What is left: Postgres away for longer than that leaves the delivery `sending`. Its next
claim tries it again, unless the retry window has passed since its first attempt: then it
ends `failed` (`lease_lost`), even if no request was ever made (rule 4 of the claim).

> Amended on 2026-12-28 (the next section): the next claim tries it again, past the
> window too.

### A worker's death ends no alert

Added 2026-12-28. A claim counts as an attempt before anything is sent, and it starts the
retry window. Until then a delivery whose worker died, and which the next worker reached 30
minutes later or more, ended `failed` (`retry_window_ended`) with no new try. An example: the
host stops one second after the claim of an incident's "opened" and is back after 35 minutes.
Nobody was told, and no receiver had refused anything.

Now a delivery taken over from a dead worker is tried again at any age under
`PULSE_DELIVERY_MAX_AGE_HOURS`. The window keeps its one meaning, how long a receiver that
fails is retried: if the new try fails after the window's end, that ends the delivery, as
before. The lease, the ids, the order, the pacing and the limits are unchanged, and the claim
reads the age and the destination first: past the window too, a delivery too old ends
`expired`, and one whose destination is gone ends `skipped`.

**A message that kills its worker.** Without the window something else has to end it. One such
message is real: a receiver that sends its answer a byte at a time never reaches a step's
timeout, so its worker is killed at the hard limit, every time. But a bad release or too little
memory kills every worker too, and then no message is to blame. The claim cannot tell the two
apart, so it gives an alert many hours and few tries. It counts the cycle's `lease_lost`
attempts:

- After the first, the delivery is tried again at once: its lease and the sweep were a wait
  already, and one death says nothing about the message.
- After each further one it waits, counted from the dead worker's lease: 15 s, doubling to 60
  minutes, half to all of it. So the wait is about as long as the trouble has lasted. 60 minutes
  is also the longest wait for a `Retry-After` or an hourly slot.
- The 20th ends it `failed` (`send_failed`, `last_error` `lease_lost`), with a `delivery_failed`
  line. The delivery log shows its attempts, and it can be sent again by hand, with a new count.
- An attempt with a recorded result does not start the count again. So 20 is the most workers one
  delivery can kill in a cycle, whatever its receiver mixes.

The delivery code run on a pinned clock: 10 alerts to 2 destinations, every worker dies after its
claim and a new one is there at once, then the fault is repaired. One run each, default settings:

| Every worker dies for | Before: ended | 12 in a row, waits to 5 min: ended | **20, waits to 60 min (chosen)**: ended; the others sent after the repair, median and longest |
|---|---|---|---|
| 10 min | 0 of 10 | 0 of 10 | 0 of 10; 2 and 3 min |
| 30 min | 0 | 1 | 0; 3 and 27 min |
| 35 min | 10 | 7 | 0; 20 and 29 min |
| 1 h | 10 | 10 | 0; 37 and 56 min |
| 4 h | 10 | 10 | 0; 21 and 35 min |
| 8 h | 10 | 10 | 3; 13 and 53 min |

One delivery whose every try is killed, simulated (4,000 runs each, the sweep every minute at a
random phase; the median time to the end, then the 5th and 95th percentiles):

| Rule | Webhook, Slack: tries, given up after | Mail: tries, given up after |
|---|---|---|
| Before: tried at each sweep until the window ends | 31, 31 min (30 to 31) | 16, 32 min (30 to 32) |
| 12, waits to 5 min | 12, 30 min (28 to 33) | 12, 42 min (39 to 45) |
| 12, waits to 60 min | 12, 2.4 h (2.0 to 2.8) | 12, 2.6 h (2.2 to 3.0) |
| **20, waits to 60 min (chosen)** | 20, 8.4 h (7.7 to 9.2) | 20, 8.7 h (8.0 to 9.5) |
| 24, waits to 60 min | 24, 11.5 h (10.6 to 12.4) | 24, 11.8 h (10.9 to 12.8) |
| No count, the age limit only | 73, 48 h | 71, 48 h |

Why 20: about a night, in which nobody may see that the workers die, for fewer killed workers
than before (31 for a webhook). Each further try buys about 45 minutes and costs one more killed
worker, and one more repeat at a receiver that had the message; Slack shows each. With no count
at all, a receiver that kills its workers would cost 73 per alert, and the alert's ending would
wait two days behind it. [RabbitMQ](https://www.rabbitmq.com/docs/quorum-queues) also gives up
after 20 by default, without such waits. Assumed, not measured: that a fault that kills every
worker is found within about 8 hours. The `delivery_failed` lines named in _When to revisit_
check it, but come only once alerts are lost.

The early sign is the `delivery_lease_taken_over` line (WARNING, with `lost`, how many workers
died): from the first death, and on several deliveries at once when the fault is not one
message's. `/ready/pipeline` does not show such a fault. Its `delivering` looks for a delivery
due for 5 minutes with no attempt started since. While new workers replace the dead ones, attempts
go on starting and each wait moves the due time ahead, so it stays green. Someone has to read the
logs or the delivery log.

| Where the count is kept | Gives | Costs |
|---|---|---|
| **The attempts' rows (chosen)** | no migration, one truth, right after a rollback too | one count over the delivery's own attempts per takeover, none per ordinary claim |
| A column on the delivery | no read | a migration, and a second record of what the attempts say |
| Redis | nothing in Postgres | lost with Redis, which can be the same outage |

What it makes worse:

- A delivery whose receiver had it when the worker died is now repeated past the window as well,
  with the same `webhook-id`.
- An alert held back by dying workers can come up to an hour after the repair, unless the next
  death was its 20th. A pending delivery cannot be hurried by hand.
- An incident's ending can wait about 8 hours for its opening, not 32 minutes, when the opening
  keeps killing its workers. Other alerts to that destination go on between the tries.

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

### The hourly limit delays, it never ends a delivery

Amended 2026-12-27. Until then a delivery whose next slot fell after its retry window
ended `failed` (`rate_limited`). When many monitors go down together and their
receiver is down too, the retries use the hour's 600 attempts within minutes, every
next slot is then about an hour after the outage, past every window, and the alerts
were given up although the receiver had come back. Run through the delivery code on a
pinned clock, one receiver answering 503 and then 200, 100 deliveries at once:

| The receiver is back after | Ended `rate_limited` before | Now |
|---|---|---|
| 7 min | 81 of 100 | all sent, the last after 60 min; 681 attempts |
| 12 min | 100 of 100 | all sent, the last after 60 min; 700 attempts |

| Option | Gives | Costs |
|---|---|---|
| End it at once, as before | nothing late | alerts lost by a limit of Pulse's own, with the receiver well again |
| **Wait for the slot, past the window too (chosen)** | nothing is given up without a last try | an alert can come an hour late, more when the hour stays full; it says how late it is |
| Leave the limit out for retries | no wait | a failing receiver gets attempts without a bound |

What still ends a waiting delivery: once it gets its slot after its window, that
attempt is its last, sent or `failed`; if it never gets one, its age limit
(`PULSE_DELIVERY_MAX_AGE_HOURS`, `expired`), read at every claim before the slot. No
attempt starts after that limit; `expired` can be recorded later than it. A slot is at
most 60 minutes away, so its message comes at most 60 minutes after the limit, and the
claim ends the delivery. If that message was lost, the sweep queues another 2 to 3
minutes after the slot ([ADR 0062](0062-unsent-deliveries.md)): about 63 minutes after
the limit. Time in the queue, or with `deliveries`, `beat` or the broker down, comes on
top.
`rate_limited` stays a reason: rows ended that way are kept, and the previous release
writes it.

### The mail limits delay, they never end a delivery

Added 2026-12-27. Until then a mail over a limit was an attempt that failed: it began
the retry window, used one of the organization's 600 attempts an hour, and past the
window ended the alert (`retry_window_ended`). Run through the delivery code on a pinned
clock with one worker, a mail taking 0.5 s, the default limits (60 a minute, 100 an hour):

| Alerts by mail | Before: lost, last sent, attempts | Now: lost, last sent, attempts | Claims that found no place, now |
|---|---|---|---|
| 300 at once, 1 mailbox | 100, 61 min, 560 | 0, 2.0 h, 300 | 420 |
| 300, one a second, 1 mailbox | 101, 60 min, 503 | 0, 1.9 h, 300 | 327 |
| 600 at once, 1 mailbox | 400, 61 min, 1,100 | 0, 5.0 h, 600 | 1,740 |
| 150 at once, 150 mailboxes | 0, 60 min, 260 | 0, 60 min, 150 | 90 |

"Last sent" is counted from the alert. In the 300, another organization's first alert,
made 31 s after the storm began (the minute then full), left after 30 s; before, after 50 s.
In the 600, a webhook alert of the same organization made after 5 minutes left at once;
before, after 55 minutes.

The claim reads both limits last, once the delivery could otherwise start, so a mail that
waits holds no lease, no pacing and no attempt. A refusal by the relay or the recipient
keeps its meaning: an attempt, retried in the window, the end after it.

| Where the limits are read | Gives | Costs |
|---|---|---|
| At the send only, never ending the delivery | the fewest lines | each refusal an attempt: 760 for 300 mails, out of the 600 an hour the webhooks share |
| Reserved in the claim's transaction | no place is ever lost between the two | the installation's one mail lock waits on, and is held with, an organization's locks; the reservation's foreign key locks the organization's row after its deliveries, an organization's restore the other way round, so the two can deadlock (read in the code, not reproduced) |
| **Read in the claim, reserved at the send as before (chosen)** | no new lock; the mail lock held as briefly as before | two workers can both see the last place: the one that loses it is put back, its attempt row deleted and its counts as they were, or skipped if its destination went meanwhile |

A mail lock busy for 2 s is no answer from a limit. It stays an attempt,
`relay_unavailable`, which `/ready/pipeline` counts ([ADR 0058](0058-readiness-and-pipeline-health.md)):
a lock that stays busy stops every mail. It is never the last one: past its window the
delivery is tried again within 5 minutes.

It counts in the organization's 600 an hour too, since it keeps a worker process for those
2 s. Run on the pinned clock with one worker, the lock busy for 3 hours and a webhook alert
of the same organization every 10 minutes:

| Mails waiting | Counted (chosen): longest wait of a webhook, process time an hour | Not counted |
|---|---|---|
| 20 | none, 13 min | the same |
| 60 | 26 min, 20 min | 1 min, 37 min |
| 120 | 47 min, 20 min | 6 min, 60 min: one process does nothing else |

Not counting them moves the cost from the organization's own webhooks to everyone's
processes. What is cured instead is the cause: a worker that stopped with the lock loses it
after 5 s ([ADR 0045](0045-outgoing-email.md), _Exact limits_). With 60 mails waiting that
costs 3 tries, and the last is sent after 36 s.

| When a waiting mail looks again | Gives | Costs |
|---|---|---|
| When the next place frees, all of them | the simplest; in a burst as good, its places freeing as fast as mails go | places spread over the hour each wake everyone: 3,240 claims in vain for 80 mails at 20 an hour, half the square of those waiting |
| At its own place, however far | one claim in vain each | places counted behind mails that end without being sent (a deleted mailbox) stay unused, and the alerts behind them late by hours |
| **At its own place, after an hour at the latest (chosen)** | an unused place is found within the hour | a claim for each hour a mail waits, when only its organization's hour is full: 200 in vain for the same 80 |

Its own place: as many places on as the organization has older mails pending. The hour is
the limit's own window. Claims in vain, measured on the pinned clock with one worker:

| Workload | Claims in vain |
|---|---|
| One organization, its 100 places spread over the hour, 300 mails at once | 600 |
| The same, 600 mails | 2,100 |
| 20 organizations at once, 30 mails each: the installation's minute is full, no hour is | 2,700 in 10 min |
| The same, 60 mails each | 11,400 in 20 min |

With one organization a mail looks once an hour, at most 48 times: the claims in an hour
grow with the mails waiting, their sum over a storm faster than its mails. With the
minute full by several organizations, each counts only its own older mails, so their
mails wake for the same places and look again about every minute: twice the mails, four
times the claims, 9.5 for each mail in the last row. Before, the same 1,200 made 7,800
attempts, which counted against each organization's 600. A claim in vain took 14 to 27 ms
with up to 20,000 mails waiting.

### Copies of a message

Added 2026-12-28. A delivery can have more than one queue message. The broker hands out
again a message a worker has held for an hour (its visibility timeout), as one waiting an
hour is while every process is busy, and the sweep queues a delivery 2 minutes late whose
message is only behind others. The first copy's claim moves the delivery to its next
time; the others then found it not due and queued themselves again, so copies stayed as
long as the delivery waited, and each busy spell made more. With a real worker, the hour
and the timeout scaled to 30 s and 200 mails waiting, three spells of 45 s with every
process busy left 2, 4 and 8 messages for each mail.

| Option | Gives | Costs |
|---|---|---|
| Wait less than the timeout, or raise the timeout | fewer copies | a longer busy spell still makes them, the sweep's too, and none ever goes |
| No message for a long wait: the sweep queues it | none of the broker's copies | every such alert 2 to 3 minutes later than its place |
| **A message more than 5 minutes early is not queued again (chosen)** | whatever made a copy, it ends at the delivery's next long wait; nothing is later | on a worker whose clock is more than 5 minutes ahead of the database's, a wait longer than that ends 2 to 3 minutes late, by the sweep |

The 5 minutes are the longest delay after an ordinary failure, so those retries are never left
to the sweep. The same run now leaves one message for each mail after each spell. It holds for
every long wait: a mail limit, the hourly limit, a `Retry-After`, and the wait after a second or
later worker's death, up to 60 minutes (_A worker's death ends no alert_). While only the
installation's minute is full the waits are shorter, and a copy stays until the mail is sent.

What still ends a waiting mail is its age limit, as for the hourly limit above. The limits
are counted in Postgres: with Redis down the wake-up is lost, not the place, and the sweep
queues the delivery ([ADR 0062](0062-unsent-deliveries.md)).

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
image, with `worker`'s health check, restart policy and a 145 s stop grace period
(above the hard limit's most, a mail's 135 s); its memory limit is `PULSE_DELIVERIES_MEMORY`
(768m: four idle processes measured about 570 MiB). It is on the default network
only: nothing it sends goes to a monitored target.

### Lock order

After the organization-level locks of ADRs 0034 and 0040 (no service here takes
the organization row): **the organization's claim lock, then the destination row,
then delivery rows, then attempt rows**. The claim and the record take the
destination before the delivery; the claim `FOR SHARE`, the record `FOR NO KEY
UPDATE`, since it writes the destination's health (amended 2026-12-15, ADR 0063:
two records of one destination queue instead of deadlocking). A destination's test
takes only the destination, `FOR NO KEY UPDATE`. A manual retry (amended
2026-12-17, ADR 0063) takes the destination `FOR SHARE`, then every delivery of its
order (destination and ordering key) `FOR NO KEY UPDATE` in id order, and no claim
lock: a claim of the same order waits for it, or it for the claim. `change_destination` and
`delete_destination` take the destination (`FOR NO KEY UPDATE`), then update its
deliveries, then lock the openings those belong to (`FOR NO KEY UPDATE`, in id order;
amended 2026-12-27), as a claim does that ends a delivery untried: of two last
deliveries ending at once, the later sees the other's end. `FOR SHARE` conflicts with `FOR NO KEY UPDATE`, so a claim and a
destination change wait for each other: no attempt starts after a switch-off or a
deletion commits. One claimed first reads its row once more right before the
request (amended 2026-12-16, with ADR 0059): still `sending` with its lease token, the lease not passed on the
database's clock, its notification not stripped by a monitor's purge and its
destination neither deleted nor switched off (the switch-off since 2026-12-27).
If not, it sends nothing. When the destination is the cause, the worker ends the
delivery itself (since 2026-12-27; before, it waited for the lease to run out): in
one transaction, the destination `FOR SHARE`, then the delivery while it is still
under its token, `skipped` with `destination_deleted` or `destination_inactive`.
Its attempt row goes and is not counted, since no request was made: the
organization's place and its hour's slot are free at once, and a destination never
tried is owed no ending. Otherwise it records nothing, as a lost lease: the lease
runs out and the next claim ends it (`monitor_deleted`) or takes it over. One past
that read finishes and is recorded; a worker that pauses between the read and the request can still send once. Producers lock no destination: their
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

### A deleted organization

Every task of a deleted organization stops where it starts, `send_delivery`
included, so nothing is sent while it is deleted and its deliveries stay as they
are. Its restore ends every delivery still waiting, `skipped` with
`organization_was_deleted`: pending ones, and sending ones whose lease has passed
(their open attempt `lease_lost`). It takes the organization row, then the
delivery rows in id order, and neither the claim lock nor a destination row
([ADR 0061](0061-deleted-organizations.md), Part 3).

### Reasons and what is kept

`reason` is a code from `notifications.models.Reason`; an attempt's `error` is a
code (`timeout`, `connection_refused`, `connection_error`, `name_not_resolved`,
`blocked_address`, `cannot_decrypt`, `send_failed`, `lease_lost`) or the HTTP
status. Never a URL,
a body, a header, an address or a secret, in the rows or the log lines, which carry
ids, the type, the outcome and the reason. Credentials are decrypted in the worker,
for one attempt; credentials no key opens end the delivery `failed`
(`cannot_decrypt`) at once, with nothing sent and nothing retried. A fault in Pulse
while sending (an exception the strategy did not turn into an outcome, the database's
`OperationalError` apart) ends it
`failed` (`send_failed`) the same way, and the `delivery_send_failed` line names the
exception's type, never its text, which can hold the URL: a bug repeats on every
attempt, and an attempt left `sending` would hold back what follows it. `send_failed`
with `last_error` `lease_lost` is the other case: 20 workers died sending it, no exception
was seen and only the `delivery_failed` line is written (_A worker's death ends no alert_). A
`Retry-After` is read as ASCII digits (12 at most) or an HTTP date; anything else is
ignored.

### At least once

Receivers may see a repeat: a worker killed after sending and before recording, a
lease taken over, a manual retry later (ADR 0063: a new cycle on the same row).
Every repeat carries the same `webhook-id`;
receivers drop repeats by it (README).

## Slack and email

**Slack.** The body is `{"text": <the line>}` with `&`, `<` and `>` escaped, so
no value mentions anyone (`<!channel>`) or hides a link, and with no URL or domain
Slack would link by itself: each dot inside a word (the full-width and ideographic
full stops too, which Slack reads as dots) becomes a one-dot leader (`․`)
and each `://` a ratio sign (`∶//`), which read the same and link nothing. Options
were (a) this (chosen); (b) escaping only, saying bare URLs are linked: a monitor's
name could put a link in every alert; (c) Slack's Block Kit with plain text: Slack
still links URLs in it; no signature (the URL is
the credential). Sent through `core.outbound` like a webhook, judged at every
attempt. 2xx sent. 400, 403, 404 and 410 are Slack's answers for a bad payload,
a revoked or removed webhook and an archived channel: final, `slack_rejected`,
with Slack's word (`no_service`) as the error when the body is one, read up to 64
bytes; anything else in the body leaves the status alone. A redirect is final
(`redirect_refused`), as for webhooks: it is never followed, so retrying cannot
change it. 429 waits its `Retry-After`; other statuses and no answer are retried.

**Email.** Sent with `core.mail.send` for the organization the task runs in,
`kind` `alert`, so its hour and the installation's minute count it (ADR 0045):
the subject and the text, `Auto-Submitted: auto-generated`, and a `Message-ID`
made from the delivery's id at the sender's domain, so a repeat has the same one
and a mail client can drop it. An ending answers its opening: `In-Reply-To` and
`References` name the `Message-ID` of the first delivery of its ordering key to
that destination. A recipient refused for good (5xx) is final, `email_rejected`,
the error the reply code and the relay's words with every address replaced
(`core.mail.shown`: the recipient's, its ASCII form, any other). A reply with no
code (smtplib's -1) is retried as `unreadable_reply`, no status. Retried too: a
refusal before the relay has the recipient, at the greeting, HELO, AUTH or MAIL FROM
(`relay_refused`, with its code; a refused login or sender also logs ERROR in
`core.mail`); a temporary refusal from RCPT on (`recipient_refused`, with its code);
no relay (`relay_unavailable`), or no answer once it has the recipient
(`recipient_unanswered`); and mail turned off (`mail_off`: the operator may turn it on
within the window). A mail limit is no attempt (_The mail limits delay, they never end a delivery_). The step tells
the relay's failures from the recipient's, which `/ready/pipeline` needs (ADR 0058).

**The installation's mail minute** (ADR 0045 left this to email destinations).
`PULSE_EMAIL_MAX_PER_MINUTE` (60) keeps Pulse under its relay's rate; alert mail
and account mail (resets, invites) count in it together.

| Option | Gives | Costs |
|---|---|---|
| (a) One shared minute (chosen, as built) | No new setting or count; the whole minute serves whoever needs it; the relay's rate is never passed | One organization's burst (up to its hour, 100) can hold every other mail, a password reset included, for one or two minutes; each waits its slot within its own schedule |
| (b) Separate budgets, alert and account mail each with a part of the minute | A reset or invite never waits on alerts | One more setting the operator must split to stay under the relay's rate; each part idles while the other waits |
| (c) Account mail first: a few slots of the minute kept for it | Resets keep moving in an alert storm, the minute still shared otherwise | One more count under the mail lock; alerts wait more often |
| (d) A share of the minute per organization | One organization cannot hold the others' alerts | One more count under the mail lock; a quiet installation's minute goes unused while one organization waits |

(a) until the signal in "When to revisit" shows; then (c), which protects the mail
a person waits for at the lowest cost.

## Alerts through destinations

An incident event is still one `alerts` row (`uq_alert_incident_kind`: a repeat
records nothing, ADR 0006), made by `monitors.alerting.queue_alert` in the
transaction that opens, resolves or closes the incident. The same transaction makes
its notification, `incident.opened`, `incident.resolved` or `incident.closed`,
and the alert points at it (`alerts.notification_id`):

- `dedup_key` `alert:<id>`, `ordering_key` `incident:<id>`, `group_key`
  `monitor:<id>`; the opening is sequence 1, the ending sequence 2 and `closes`.
  The group key comes from `monitors.alerting.group_key_for_monitor`, the one place
  every reader of a monitor's notifications (its deletion, its purge) builds it.
- The opening goes to the destinations `monitors.routing.destinations_for` names:
  every usable destination of the organization's scope, until routes choose among
  them. The ending goes to those the opening was owed to (section "Producing").
- The payload is the webhook body alerts had (organization, alert, event,
  monitor, incident, times, `closed_reason`), stored once. Each attempt words the
  message again from the incident as it is then (`monitors.alerting.render`,
  registered for the three kinds when `monitors` loads): a webhook gets the stored
  body plus `incident_state`, Slack one line, a mail a subject and the facts.
- Deleting a monitor skips its openings not yet sent (`monitor_deleted`), then
  queues a "closed" for each incident it closed; its text names who deleted it.

`PULSE_WEBHOOK_URL`, `PULSE_WEBHOOK_SECRET`, `PULSE_ALERT_MAX_ATTEMPTS`,
`PULSE_WEBHOOK_TIMEOUT_S`, `monitors.clients.webhook_client` and the catcher's
`/webhook` go. Settings no longer read warn at start while `.env` sets them
(`pulse.W002` names `PULSE_DELIVERY_TIMEOUT_S`, `pulse.W003`
`PULSE_DELIVERY_RETRY_MINUTES`), and so fail `make deploy-check`: the upgrade
removes them first, which a rollback allows, since v0.2.0 reads both with a default
of 5. `PULSE_WEBHOOK_URL` is shown too, as information
(`pulse.I001`): it no longer sends anything, and an installation that still sets it
is one whose organizations may have no destination yet. Not a warning: the upgrade
note asks to keep the line for a rollback, and `make deploy-check` fails on any
warning, so a warning would fail every upgraded host's checklist until the next
release. An information prints at start and in `deploy-check`, and fails neither.
The secret shows nothing. `make seed` gives each demo organization a webhook, a Slack channel and
an on-call mailbox, all into the catcher.

**Across the release** (ADR 0041). Migration `monitors.0036` adds
`alerts.notification_id` (nullable) and gives `status` and `attempts` database
defaults; the model drops `status`, `attempts` and `sent_at`, the table keeps them,
so the previous release still reads and writes them. `send_alert` stays one
release as a stub: an alert the previous release made and had not sent (old
`status` `pending`, no notification) gets its notification once, under the alert's
row lock; any other is left. Options for an alert pending at the upgrade:

- (a) The stub hands it over (chosen): one alert at the switch, ten lines, and the
  queue message that was going to send it does.
- (b) A data migration makes a notification for every pending alert: runs while
  the previous release still sends them, so each would go twice.
- (c) Leave them: an incident that opened during the release is never announced.

Nothing to set at the upgrade: every delivery setting has a default. The README's
upgrade note says to keep `PULSE_WEBHOOK_URL` and `PULSE_WEBHOOK_SECRET` one more
release, so the previous image still starts on a rollback, and to create each
organization's destinations: until it has one, an opening goes nowhere. The next
release drops the three columns and the stub (the contract half).

## An organization with no active destination

Added 2026-12-27. Its openings are recorded and go nowhere. After the upgrade from
v0.2.0 every organization starts so, and only an information line counted 0
deliveries. Pulse now says it to whoever can act:

- the operator: one WARNING per opening, with ids only: `alert_not_routed` when no
  destination was active at the opening, `notification_reached_nobody` when there was
  one and every delivery ended before its first attempt (the last destination switched
  off or deleted meanwhile, or the delivery too old); and `make without-destination`, which lists the
  organizations before anything breaks;
- the organization: `warnings` in `GET /t/<slug>/` holds `no_active_destination`.

The second line is written where a delivery ends, not where the opening is routed. A
switch-off can commit between the routing and the insert of the deliveries, since
producers lock no destination; the claim then ends the delivery. Locking the
destinations while routing would close that gap only, and make every opening wait for a
destination's change. An opening whose monitor or organization was deleted is not said:
somebody ended it on purpose.

Who should see it:

- (a) The operator only. Nothing new in the API. But the operator cannot make a
  destination: only the owner and admins can, and they would have to be told by hand.
- (b) The owner and admins too, in the destination list. They already see it empty
  there; nobody looks there who does not suspect it.
- (c) Everyone in the organization, in `GET /t/<slug>/` (chosen): the first thing a
  client reads. Every member and key already reads `routed: false` on each such
  alert, so it reveals nothing new. It costs one more query on that request (it stops
  at the first active destination) and a field Pulse has to keep; it is a list of
  codes, so later warnings add no field.

A mail to the owner was left out: mail can be off, and it needs a rule on how often.
Refusing a monitor while there is no destination was left out too: it would break
every script that makes the monitors first.

## Signed time and version

Added 2026-12-26. A signature over the body alone says who made it, not when: a
captured "resolved" sent again during a real outage still verified, for ever. And no
body said which format it had.

**What is signed**, and in which headers, is [ADR 0074](0074-standard-webhooks.md)'s: the
delivery's id, the attempt's time and the body, as Standard Webhooks says.

- **The receiver enforces the window.** Only it knows its clock and its tolerance. The
  README's guide and the catcher use 300 s ("Why 300 s and 7 days", below).
- **Every attempt is signed again**, so a retry an hour later is not stale.
- **The time is the attempt's**, read once from the database's clock at the claim, not
  read again at the signature. The whole attempt ends within its hard limit, 2T + 5 s, so
  the time is at most that old when the request leaves: 15 s with the default
  `PULSE_DELIVERY_TIMEOUT_S` (5), 65 s with the longest (30). One exception: when the
  destination's type cannot be read as the message is queued, the message carries a
  mail's limit, 135 s at most, still well inside 300 s.

**Why 300 s and 7 days.** Both are advice to receivers; Pulse enforces neither.

- *The window has a floor*: the age a genuine request can have, 65 s at most (135 s in the
  exception above), plus the difference between the database's clock and the receiver's.
  300 s leaves 235 s for the clocks (165 s in the exception). Below the floor, a slow
  attempt could be refused as a replay, so the README tells receivers 135 s.
- *It has no sharp ceiling*: inside it, a replay is still dropped by `webhook-id`, as long
  as the receiver keeps ids for longer than the window. A shorter window protects only a
  receiver that keeps no ids.
- *300 s is also what others use*: the default of [Stripe's libraries](https://docs.stripe.com/webhooks),
  [Slack's advice](https://docs.slack.dev/authentication/verifying-requests-from-slack) and the
  [Standard Webhooks](https://github.com/standard-webhooks/standard-webhooks) reference library. None of
  them says why, so the floor above is the reason here, not their choice.
- *Assumed, not measured*: that receivers' clocks are within 165 s of Pulse's. To check it:
  a receiver logs its clock minus `webhook-timestamp`; in Pulse, a wrong clock shows as 401
  on every attempt and `receiver_auth_refused` in the delivery log.
- *Ids for 7 days cover every repeat Pulse makes by itself*: no attempt starts once a
  delivery is older than `PULSE_DELIVERY_MAX_AGE_HOURS`, 168 at most. At the limit of 600
  attempts an hour for an organization, that is at most 100,800 ids of 36 characters, about
  3.6 MB, and it does not grow with the months.
- *They do not cover a retry by hand made later*: its age counts from the retry (ADR 0063).
  It is a `failed` or `expired` delivery, which the receiver has handled only if its answer
  was lost. One that must never act twice keeps the ids for good.

**What the body says.** Pulse's own fields are the same for every event: `version` (1),
`event_id`, `event`, `organization_id`, `organization`, `occurred_at`, `delivery_id` and
`attempt`. They are added at each attempt over the producer's fields, and win on a name
both have. The stored payload of an alert keeps its `event` and organization: after a
rollback, the previous release sends it as it is. A test of a destination has them too,
its id as both `event_id` and `delivery_id`. An alert also says `fallback`, false until
fallback routes exist.

Repeats are dropped by `webhook-id`, which is signed. The body's `delivery_id` is the same
id, for a receiver that stores bodies and not headers.

The release drill (ADR 0041) runs the previous release against this commit's catcher, so
there, and only there, the catcher also takes a body-only signature
(`CATCHER_BODY_SIGNATURES`). It goes once the previous release signs as ADR 0074 says.

## Not done here

- Dropping `alerts.status`, `attempts` and `sent_at` and the `send_alert` stub: the
  next release.
- Two signatures while a secret rotates; routes; the fallback; purging deliveries.
  Ping, the delivery log and manual retry are ADR 0063's.

## Consequences

- One more container and four more database connections (README's sum).
- A slow receiver costs one process for up to its hard limit (2T + 5 s, a mail
  13 reads); the organization's other
  deliveries and every other organization's keep moving.
- Every attempt is a row, save one stopped right before its request: 600 an hour at most per organization. A purge strips
  attempts and removes none (ADR 0059): they stay until delivery-log retention
  (ticket 61).

## Known limits

- At least once: a receiver may get a repeat, and Slack shows one twice; a mail
  repeat has the same `Message-ID`, which most clients, not all, show once.
- One organization's burst of alert mail can fill the installation's minute:
  every other organization's mail, password resets included, waits for the next
  one.
- Resolved by [ADR 0062](0062-unsent-deliveries.md): a lost queue message
  (broker down at the commit, Redis emptied) no longer leaves its delivery
  `pending`: the sweep queues it about 2 minutes after it was due.
- An attempt's wall-clock bound is its hard limit (2T + 5 s, 65 s at most; a
  mail's 135 s at most), not T: a receiver that trickles bytes costs one killed process
  per try, 20 in a delivery's cycle at most, also when it answers now and then (_A worker's
  death ends no alert_). A retry by hand starts a new cycle.
- What still ends an alert nobody received: a refusal retrying cannot change; a try that fails
  after the retry window, so a receiver or a mail relay down for longer than it; the age limit;
  20 workers that died sending it. A fault that kills every worker for about 8 hours or longer
  can so end every alert that waited through it, not only the two in flight at one time. How
  many depends on how many wait and how long it lasts: 3 of 10 in 8 hours, in the run above.
- Resolved by [ADR 0062](0062-unsent-deliveries.md): a delivery whose task dies
  after the claim (killed at the hard limit, out of memory, the container stopped
  mid-attempt), or whose result cannot be recorded (Postgres away for longer than the
  tries to record it), is queued by the sweep once its lease runs out and taken over
  (first attempt `lease_lost`).
- `DELETE /destinations/<id>/` answers 404 for an unknown destination before it
  reads `?confirm`, as every route answers the object before the input.
- An organization sends at most 2 deliveries at once, one per destination: a burst
  to many destinations is sent in turn, each claim refused for pacing tried again
  2 s later.
- Past `deliveries_per_hour` every waiting delivery comes due at the same slot, and
  those that do not get it wait for the next one: a claim each. In the storm above
  with 300 deliveries and 12 minutes, 1,200 claims for 900 attempts.
- 300 alerts at once to one mailbox take 2 hours, 600 take 5: a mail each, 100 an hour.
- Retries to a receiver that is down use up the hour, so a new outage waits too, a
  working receiver's as well.
- Order holds within one ordering key and destination only.
- A URL or address changed between an attempt's claim and its request: that attempt
  goes to the old one, as a request already on its way does; the next goes to the
  new one.
- A destination switched off while a worker holds one of its deliveries, and on again
  before that worker reads or records, is still sent it: by the same attempt, by a
  retry, or by the next claim once the lease has run out.
- "Sent" means the receiver or relay accepted it; a later bounce is not seen.
- Pulse cannot tell whether a receiver checks the signed time: one that does not
  accepts a captured request for ever.
- A receiver that forgets ids after 7 days takes a later retry by hand as new, even if it
  had handled the delivery and only its answer was lost.
- A receiver whose clock is more than its window off refuses every webhook (401, retried
  until the window ends, then `receiver_auth_refused`).
- The body's format is held by tests (`tests/monitors/test_alerts.py`), not by CI's
  comparison with the last release (ADR 0041).
- An ending can reach a receiver that did not keep its opening (an attempt it
  answered with an error still counts as told).
- A destination's 409 counts open incidents at the request: one opening right
  after a confirmed change uses the new address.
- Until routes: every usable destination of the organization gets every
  "opened", and an organization with none is not alerted at all; it is said
  (section "An organization with no active destination").
- Incidents open across the upgrade: their ending goes to no destination (their
  opening has no delivery to be owed by). After a rollback alerts go to
  `PULSE_WEBHOOK_URL` again, and deliveries still pending wait for the next upgrade.
- A "closed" names who deleted the monitor by email, or the API key by its prefix,
  in Slack and mail, which leave Pulse.
- `alerts.status`, `attempts` and `sent_at` stay in the table, unused, until the
  next release drops them.
- Each attempt connects to the first address its host resolves to, as a check does
  (ADR 0015): a receiver whose AAAA address does not answer while its A does is
  retried until the window ends, where a client trying both would have sent it.

## When to revisit

- `PULSE_DELIVERY_TIMEOUT_S` may go above 30, or an attempt gains a network step: the
  window's floor (2T + 5 s) moves, and the guide's 300 s with it.
- Receivers report genuine requests refused as stale: their clocks differ by more than
  assumed; measure the difference before changing the window.
- A field must change or go: the body's `version` 2, announced as ADR 0041 says.
- The delivery log shows deliveries that failed at the end of the window and were
  sent by a manual retry within the next hour more than a few times a month: a
  longer window, or one per destination.
- `delivery_failed` lines with `send_failed` whose last attempt is `lease_lost`: find what
  killed the workers. If it was the host or a release and not the message, more than 20 tries,
  or an alarm on the earlier `delivery_lease_taken_over` lines, which `/ready/pipeline` leaves out.
- `deliveries` is measured as a bottleneck (queue depth, claims refused for pacing,
  claim lock waits): more processes, or pacing per destination only.
- `delivery_rate_limited` lines in an organization whose receiver is failing: its
  retries hold back other alerts, and need a rule of their own.
- A customer needs more than 2 deliveries of one organization at once: raise
  `concurrent_deliveries` for it once limits are stored per organization.
- `delivery_rate_limited` lines for mailboxes of several organizations in one minute, or
  password resets waiting on alert mail (`password reset not mailed` lines): account
  mail first (c), or a share of the minute per organization (d).
- A paging channel is needed (one more strategy), or the delivery log,
  routes and the fallback are built: each reads this machine as it is.
- An organization's `alert_not_routed` lines go on although `warnings` says it: tell
  its owner by mail.

## Amended 2026-12-26: no index twice

Django gives each foreign key an index of its own. Four of them repeated the start of
another: `deliveries.destination_id` and `deliveries.notification_id`,
`delivery_attempts.delivery_id` and `alerts.incident_id`. They are gone
(`db_index=False`), and `tests/core/test_indexes.py` fails on the next one.

Every index is written when a delivery is made, claimed and ended, because each step
changes an indexed column. Measured on 2026-12-26 at 361286e5, with and without the
four, on Postgres 16 with 160,590 deliveries, three rounds in turn of 60 deliveries
made, claimed and sent by the application's own code: the writes to `deliveries` and
`delivery_attempts` touch 79 pages a delivery instead of 90, 12% fewer.

The three on deliveries and attempts were 9.8 MB, about 64 bytes for each delivery
kept. Purging a monitor with 9,000 deliveries touches 511,000 pages instead of 583,000,
in about the same time. The delivery log, the claim, the sweep and the purge read by
the other indexes: no plan got slower.

Again on 2026-12-27 at c842aed7, with 280,446 deliveries: purging a destination with
93,482 of them touches 3,978,000 pages instead of 4,827,000, and a monitor with 1,500
incidents 546,000 instead of 633,000. The dearest price found is a page of alerts of a
monitor with few of them: 365 pages instead of 341, in the same 0.4 ms, because the
unique indexes are wider.

When to revisit: the test fails on an index that is wanted all the same, such as a
narrow one a hot query reads much faster than the wide one.
