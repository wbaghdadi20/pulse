# 54. Delivery per destination: one machine, a lease per attempt, retried on its own

- Status: accepted; built in parts. The machine, the webhook's sending, the
  `deliveries` container, the 409 for open incidents and the catcher's inboxes on
  2026-12-14; Slack and email sending the same day (section "Slack and
  email"); alerts through destinations, retiring `PULSE_WEBHOOK_URL`, the same
  day (section "Alerts through destinations"). The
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
   every 2 s, until it ends (amended 2026-12-15).
4. `sending` with an expired lease: taken over. Its open attempt becomes
   `lease_lost`, the delivery `pending` again; past the retry window it ends
   `failed` (`retry_window_ended`, `last_error` `lease_lost`): a lost attempt is an
   attempt.
5. Older than `PULSE_DELIVERY_MAX_AGE_HOURS` from `age_from`: `expired`
   (`not_sent_in_time`), no attempt. A delivery no message reaches is queued by
   the sweep ([ADR 0062](0062-unsent-deliveries.md)), and its claim ends it here:
   the claim is the only writer of a delivery's state.
6. The destination deleted or inactive: `skipped` with that reason.
7. A delivery to the same destination with the same ordering key and a lower
   sequence still `pending` or `sending`: wait; it is queued when that one ends.
8. `deliveries_per_hour` (600) attempts started in the last hour, or others in line for
   room: it joins the line (`last_error` `no_room`), past its retry window too
   (amended 2026-12-27, _The hourly limit delays, it never ends a delivery_). A mail
   waits here for `emails_per_hour` (100) and `PULSE_EMAIL_MAX_PER_MINUTE` (60) in the
   same line.
9. Pacing: another delivery to this destination in flight, or
   `concurrent_deliveries` (2) of the organization's: queued again in 2 s, not an
   attempt; its `next_attempt_at` set to the claim's time, so the sweep sees a
   message on its way ([ADR 0062](0062-unsent-deliveries.md) D9).
10. Otherwise `sending`, a new lease token, `attempts` and `cycle_attempts` up by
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
- refused by Pulse's own mail limits, the organization's hour or the installation's
  minute: `pending`, in line again (_The mail limits delay too_), past the window too;
  the attempt keeps its number, starts no window and lengthens no later delay;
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

### The hourly limit delays, it never ends a delivery

Amended 2026-12-27. Until then a delivery whose next place in the hour fell after its retry window
ended `failed` (`rate_limited`). When many monitors go down together and their
receiver is down too, the retries use the hour's 600 attempts within minutes, every
next place is then about an hour after the outage, past every window, and the alerts
were given up although the receiver had come back. Run through the delivery code on a
pinned clock, one receiver answering 503 and then 200, 100 deliveries at once:

| The receiver is back after | Ended `rate_limited` before | Now |
|---|---|---|
| 7 min | 81 of 100 | all sent, the last after 60 min; 681 attempts |
| 12 min | 100 of 100 | all sent, the last after 60 min; 700 attempts |

| Option | Gives | Costs |
|---|---|---|
| End it at once, as before | nothing late | alerts lost by a limit of Pulse's own, with the receiver well again |
| **Wait for a place, past the window too (chosen)** | nothing is given up without a last try | an alert can come an hour late, more when the hour stays full; it says how late it is |
| Leave the limit out for retries | no wait | a failing receiver gets attempts without a bound |

What still ends a waiting delivery: once it gets its place after its window, that
attempt is its last, sent or `failed`; if it never gets one, its age limit
(`PULSE_DELIVERY_MAX_AGE_HOURS`, `expired`), read at every claim before the hour.
`rate_limited` stays a reason: rows ended that way are kept, and the previous release
writes it.

Those that wait stand in one line for each organization. Before, all came due at the
next free place: every one woke for it, one got it, and the claims grew with the square
of their number, on the organization's lock and in the queue every organization shares.

| Option | Gives | Costs |
|---|---|---|
| All wake at the next free place, as before | no rule | the figures below |
| Each is promised a place, an hour after an attempt made or promised | no job looks for places | a promise goes stale: when those ahead end unsent (their destination deleted), the ones behind wait hours beside an empty hour, or expire; one that comes a few ms early loses its place |
| The sweep alone wakes the oldest | least code | an hour used up within a minute comes free within a minute: 600 woken together claim every 2 s for pacing, or a few a minute take hours |
| **A line: each message that is done wakes the next, a run each minute wakes the first (chosen)** | nothing is stored that can go stale; at most `concurrent_deliveries` are awake | a place that time frees waits up to a minute for the run; one or two more queries for each message |

- **In line**: `pending`, `last_error` `no_room`, and no message. No column. A delivery
  joins when it finds the hour full, or others in line, so none is passed.
- **Woken**: the oldest first, one for each destination with none under way, while the
  hour has room and fewer than `concurrent_deliveries` are being sent or woken. A new
  alert therefore goes at once when those ahead wait for a slow receiver. The claim
  still decides.
- **When**: after each message, and once a minute, by `wake_the_lines` (below).
- **Behind an earlier one**: an ending whose opening was sent again by hand is not in
  line until that opening ends. It would hold the place its opening needs, and a lost
  message would leave the two waiting for each other.
- `next_attempt_at` of one in line is only when it is looked at again at the latest. The
  run moves it on, so it never looks overdue; it is at most an hour ahead, so a
  release that does not know the line sends it by its own rule. At its age limit it ends
  `expired`.

**What sees the room that time makes.** In an organization whose hour is full nothing is
sent, so no message ends there to wake the next.

| Option | Gives | Costs |
|---|---|---|
| The sweep, on the queue `deliveries` | no new task | while other organizations keep that queue over a minute deep, the sweep's message expires (ADR 0062) and the line stands still. Run: 0 attempts of a full line in about 330 s |
| A queue and a container of its own | waits for nobody | one more container for a run of milliseconds |
| **`wake_the_lines` on the queue `scheduler` (chosen)** | the queue is short: only the tick is on it | that queue times everybody's checks, so the run must be short |

So that it stays short and safe there:

- **It visits only organizations that may have a line.** Redis holds a mark for one
  found empty; a delivery that joins the line replaces the mark when it commits. No mark
  means "not known", so what Redis loses costs one more look. A mark lives an hour: one
  that a failed write left wrong costs at most that.
- **It stops after 2 s** (`lines_left` in the log), and the next run goes on with those it
  left: nobody is visited again before everyone was. A visit is written down before it is
  made, so a run that is killed (hard limit 10 s) goes on with the others.
- **Two runs never overlap**: a key in Redis that lives a little longer than the hard
  limit. The message expires before the next one is sent.

Measured with the real `beat` and `scheduler` on a laptop. `beat` sends both messages at
the same moment, so once a minute the tick waits for the whole run (3 runs each; the first
finds no marks). "All": every organization has a full hour and 5 in line.

| Organizations | With a line | The tick starts late by: first run, then | The tick itself takes |
|---|---|---|---|
| 100 | none | 0.3 s, 0.02 s | 0.3 s |
| 100 | 10 | 0.3 s, 0.1 s | 0.2 s |
| 100 | all | 0.8 s, 0.9 s | 0.2 s |
| 1,000 | none | 2.0 s, 0.4 s, 0.02 s | 2.1 to 2.6 s |
| 1,000 | 10 | 1.9 s, 0.1 s | 1.9 to 2.5 s |
| 1,000 | all | 2.0 s each | 2.2 s |

So the 2 s are no more than what the tick itself takes to reach its last organization at
1,000, and with it stay below the 10 s after which a tick is dropped. With all 1,000
waiting, a run reaches about 200, and each organization is visited every 5 minutes.

Run through the delivery code on a pinned clock, messages 5 to 50 ms late, all sent in
order:

| Waiting | Claims before | Now |
|---|---|---|
| 60 (60 an hour) | 1,890 | 120 |
| 150 (600 an hour) | 11,475 | 300 |
| 1,000 (600 an hour) | about 500,000, calculated | 2,000 |
| 1,000, the hour used up within a minute | not run | 2,000 |

With 1,000 waiting in one organization, a second organization's 18 new deliveries started
after 10 s at the median before (6 had not started when the 40 s ended), and after
0.007 s now, 0.02 s at most: 4 processes on a laptop, the real claims, an in-memory
queue. Waking one costs 11 ms with 1,000 in line and 25 ms with 10,000.

No message is queued for longer than 30 minutes: the broker gives out a second copy of
one held for an hour. One due later (a `Retry-After`) is looked at on the way.

### The mail limits delay too

Amended 2026-12-27. `emails_per_hour` (100, ADR 0045) was met only by sending: a mail
over it was an attempt refused `rate_limited`, waited up to an hour for a slot, and if
others had taken that slot its retry window was over and it ended `failed`
(`retry_window_ended`), with nothing broken anywhere. Run through the delivery code on
a pinned clock, alerts to one mailbox at once, one a second:

| Alerts | Before: lost, attempts, mails recorded as held back | Now: lost, attempts, held back | Last sent now |
|---|---|---|---|
| 200 | 0, 300, 100 | 0, 200, 0 | after 1 h |
| 300 | 100, 500, 300 | 0, 300, 0 | after 2 h |

| Option | Gives | Costs |
|---|---|---|
| A refusal by this limit does not end the delivery, and nothing else changes | one condition | every wait is an attempt and a row in `outgoing_mail`, and uses the hour's 600 attempts that other alerts need |
| **The claim reads the limit first and the mail stands in the same line; one that Pulse stops while sending goes back there, and was no attempt (chosen)** | a waiting mail writes no row and uses no attempt; its retry window starts with its first real try | one more indexed count for each claim |

The installation's minute (60) is read in the same place, so a full minute ends no alert
either. Before, one that found it full at every try for 30 minutes ended `failed`.

**The installation's minute reaches every organization in turn.** Without a rule the
oldest organizations took it every minute, or an organization with other alerts on the
way took each place as it came free, and a newer one waited behind their whole backlog.
Two rules:

- `wake_the_lines` goes to the organizations by their last mail, the longest ago first;
- a message that is done wakes its organization's next mail only while that leaves a
  place in both limits: the last one is for that run.

Options: (a) a share per organization: a setting, and a count of who waits in every
schema; (b) the run alone wakes mail: two mails a minute and organization at most; (c)
an organization that has sent in this minute leaves the last place: two of its mails at
once still take it. Run through the delivery code on a pinned clock, the newer
organization's five mails behind 200 of an older one:

| Limit a minute | The last of the five sent after | The older one also sending other alerts |
|---|---|---|
| 1 | 22 min | 14 min |
| 2 (without the rules, in the queue's order: 204 min) | 10 min | 8 min |
| 3 | 8 min | 6 min |
| 6 | 4 min | 6 min |

Every organization with two mailboxes and 40 alerts each but the newest, which has five
mails; until all have their first five:

| Organizations | Limit a minute | Without the rules | With them |
|---|---|---|---|
| 5 | 6 | 36 min | 8 min |
| 30 | 10 | 15 of 30 not after 45 min | 22 min |
| 30 | 60 | 12 min | 7 min |

The cost: the run comes a minute after the last one, just before the mails that one woke
leave the minute, so while several organizations wait a full minute carries about half
its limit. A run wakes up to two mails in each organization, so from about 30 waiting
organizations with two mailboxes each a turn takes longer than one run at the default 60
(calculated).

**One that Pulse stops while sending was no attempt.** The limits are counted under
their lock right before the relay is asked, so a mail can be claimed with room and find
none: two organizations woken for one place, or an invitation in between. The record then
takes the attempt back: its row, its count, and with a first try the start of the window.
It goes back in line. Nobody counts as told by it, the mailbox is not shown failing, and
the hour's 600 keep the place. The same when the limits' lock is busy. Kept as an attempt,
an alert nobody was ever sent would count as told, and its ending would be sent.

While either is full, the mails in line are passed over: they hold back no
webhook or Slack message, in line or new, and take none of the places to send. Run on
the same terms, 50 to 300 ms between a claim and its mail, all sent in order:

| Waiting mails, 100 an hour | Claims before | Now | A webhook that comes behind them, the 600 used up too |
|---|---|---|---|
| 60 | 1,890 | 120 | not run |
| 150 | 11,475 | 300 | not run |
| 300 | not run | not run | sent within a minute |
| 1,000, the last sent after 10 h | about 500,000, calculated | 2,000 | sent within a minute |

Other mail (invites, resets, other organizations') takes from the same limits under a
lock of `core.mail`'s own, so a
place seen at the claim can be gone when the mail is sent. That attempt is refused and
the delivery is in line again, where its age keeps its turn. The attempt keeps its row
and its number in the cycle, but nothing left Pulse, so it does not start the retry
window. A mail the relay had answered before keeps its window, and is tried once after
it. `core.mail` refuses (`MailRateLimited`) before it opens a connection, so an answer
of the relay's, a rate limit included, cannot be taken for it: that one is retried
within the window as before. The age limit ends a mail that never gets a place.

A test of a destination past the hour still fails at once, and invites keep their own
retries (ADRs 0045, 0063).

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
deliveries. The line's two writers, waking the next and the run's move of
`next_attempt_at`, take many delivery rows and no destination, in the line's order and
not by id: with `SKIP LOCKED`, so they wait for nobody and cannot deadlock; a row left
out is taken by the next one. `FOR SHARE` conflicts with `FOR NO KEY UPDATE`, so a claim and a
destination change wait for each other: no attempt starts after a switch-off or a
deletion commits. One claimed first reads its row once more right before the
request (amended 2026-12-16, with ADR 0059): still `sending` with its lease token, the lease not passed on the
database's clock, its notification not stripped by a monitor's purge and its
destination not deleted. If not, it sends nothing and records nothing, as a lost
lease: the lease runs out and the next claim ends it (`destination_deleted`,
`monitor_deleted`) or takes it over. One past that read finishes and is recorded;
a worker that pauses between the read and the request can still send once. Producers lock no destination: their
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
while sending (an exception the strategy did not turn into an outcome) ends it
`failed` (`send_failed`) the same way, and the `delivery_send_failed` line names the
exception's type, never its text, which can hold the URL: a bug repeats on every
attempt, and an attempt left `sending` would hold back what follows it. A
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
within the window). One that Pulse's own limits stop was no attempt: it goes back in
line (_The mail limits delay too_). The step tells
the relay's failures from the recipient's, which `/ready/pipeline` needs (ADR 0058).

**The installation's mail minute** (ADR 0045 left this to email destinations).
`PULSE_EMAIL_MAX_PER_MINUTE` (60) keeps Pulse under its relay's rate; alert mail
and account mail (resets, invites) count in it together.

| Option | Gives | Costs |
|---|---|---|
| (a) One shared minute (chosen), alerts in turn (_The mail limits delay too_) | No new setting; no part of the minute is kept from whoever needs it; the relay's rate is never passed | A burst of alerts can hold account mail, a password reset included, for as long as alerts of many organizations keep the minute full; each waits its slot within its own schedule |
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

## Not done here

- Dropping `alerts.status`, `attempts` and `sent_at` and the `send_alert` stub: the
  next release.
- Timestamped signatures and the body's ids
  ("Signed time and payload version"); routes; the fallback; purging deliveries.
  Ping, the delivery log and manual retry are ADR 0063's.

## Consequences

- One more container and four more database connections (README's sum).
- A slow receiver costs one process for up to its hard limit (2T + 5 s, a mail
  13 reads); the organization's other
  deliveries and every other organization's keep moving.
- Every attempt is a row: 600 an hour at most per organization. A purge strips
  attempts and removes none (ADR 0059): they stay until delivery-log retention
  (ticket 61).

## Known limits

- At least once: a receiver may get a repeat, and Slack shows one twice; a mail
  repeat has the same `Message-ID`, which most clients, not all, show once.
- One organization's burst of alert mail can fill the installation's minute, but for
  one place: the sweep gives it to the other organizations in turn; account mail has no turn of its own.
- Resolved by [ADR 0062](0062-unsent-deliveries.md): a lost queue message
  (broker down at the commit, Redis emptied) no longer leaves its delivery
  `pending`: the sweep queues it about 2 minutes after it was due.
- An attempt's wall-clock bound is its hard limit (2T + 5 s, 65 s at most; a
  mail's 135 s at most), not T: a receiver that trickles bytes costs one killed process.
- Resolved by [ADR 0062](0062-unsent-deliveries.md): a delivery whose task dies
  after the claim (killed at the hard limit, out of memory, the container stopped
  mid-attempt), or whose result cannot be recorded (Postgres restarting
  mid-attempt), is queued by the sweep once its lease runs out and taken over
  (first attempt `lease_lost`).
- `DELETE /destinations/<id>/` answers 404 for an unknown destination before it
  reads `?confirm`, as every route answers the object before the input.
- An organization sends at most 2 deliveries at once, one per destination: a burst
  to many destinations is sent in turn, each claim refused for pacing tried again
  2 s later.
- Retries to a receiver that is down use up the hour, so a new outage waits too, a
  working receiver's as well.
- Order holds within one ordering key and destination only.
- "Sent" means the receiver or relay accepted it; a later bounce is not seen.
- An ending can reach a receiver that did not keep its opening (an attempt it
  answered with an error still counts as told).
- A destination's 409 counts open incidents at the request: one opening right
  after a confirmed change uses the new address.
- Until routes: every usable destination of the organization gets every
  "opened", and an organization with none is not alerted at all.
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

- The delivery log shows deliveries that failed at the end of the window and were
  sent by a manual retry within the next hour more than a few times a month: a
  longer window, or one per destination.
- `deliveries` is measured as a bottleneck (queue depth, claims refused for pacing,
  claim lock waits): more processes, or pacing per destination only.
- `delivery_rate_limited` lines in an organization whose receiver is failing: its
  retries hold back other alerts, and need a rule of their own.
- A customer needs more than 2 deliveries of one organization at once: raise
  `concurrent_deliveries` for it once limits are stored per organization.
- `delivery_rate_limited` lines of several organizations in one minute, none of which
  has used up its own hour, or
  password resets waiting on alert mail (`password reset not mailed` lines): account
  mail first (c), or a share of the minute per organization (d).
- A paging channel is needed (one more strategy), or the delivery log,
  routes and the fallback are built: each reads this machine as it is.
- Organizations that are not alerted because they have no destination (an
  opening with no delivery): a fallback destination.
