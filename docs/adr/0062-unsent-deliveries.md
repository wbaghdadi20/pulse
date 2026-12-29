# 62. Unsent deliveries are sent

- Status: accepted, built in parts:
  - part 1, work after a commit never fails what was committed: this release;
  - part 2, the sweep that queues again every delivery whose queue message was lost:
    this release.

  The choices settled before this record (a sweep of old rows rather than late acknowledgement, every
  60 seconds on the `deliveries` queue, 2 minutes overdue, at most 1000 rows per
  organization and run, `failed` and `expired` kept apart, an outage ending nothing
  by itself, after-commit work made robust) were approved on 2026-12-10. The
  engineering choices below are this ADR's.
- Builds on: [ADR 0006](0006-alert-delivery.md) (the row first, the message after
  the commit), [ADR 0021](0021-early-ack-and-grace-period.md) (messages are acknowledged
  early), [ADR 0026](0026-schema-per-tenant.md) (work after a commit runs in the
  schema it was registered in), [ADR 0054](0054-delivery-per-destination.md) (deliveries, the claim).

## Part 1: work after a commit

### Context

Pulse writes a row and does the work that follows it once the transaction commits:
queue a delivery, drop the status page's cached copy, queue a mail
(`orgs.tenancy.on_commit`, ADR 0026). Django runs those callbacks one after the
other once the commit has happened and, by default, lets an exception from one of
them out to whoever committed. With Redis down, `cache.delete_many` raises: the
incident is committed, the request answers 500, and the callbacks registered after
the one that raised never run. A request that committed answers as if it had not,
and a client that retries a "check now" or a password reset does it twice.

### Decision

**D5. A callback that raises is logged and swallowed.** `orgs.tenancy.on_commit`
runs each callback inside its own `try`, the schema switch included, and logs one
ERROR line, `after_commit_failed: <name> <exception type>`, with the traceback and
the organization's log fields (the organization the work was registered for). The
name is the callable's module and qualified name, its type's for a callable without
one (a `functools.partial`: never its repr, which shows its arguments), or the task's
for `delay_on_commit` and `apply_async_on_commit`
(`notifications.tasks.send_delivery.delay`). It also registers the callback with Django's `robust=True`, which
catches what Pulse's own `try` cannot reach. The committer carries on and the
callbacks after it run, each in its own schema.

| Option | Gives | Costs |
|---|---|---|
| `robust=True` alone | one keyword | Django's own line (`Error calling <name> in on_commit() (<message>)`) puts the exception's text in the message, without the organization's fields |
| **Pulse's `try` and `robust=True`** (chosen) | one Pulse line naming the organization and the callback; Django's keyword is the safety net | two layers, the second used only for what the first cannot catch |
| Each caller wraps its own callback | precise ids in each line | every future callback must remember; the one place that registers them is the place to do it |

What the line carries: every callback registered today queues a task, drops a
cache entry or logs a line, with ids and cache keys. None holds a customer's URL,
an address or a secret. The exception's message and traceback are in the line too:
today a library's connection error, for example `Error 111 connecting to
redis:6379`, which names a host and port, never a password. A callback whose
exception could carry a value (a URL with a token, an address) catches it itself and
logs its type only, as sending a delivery does.

What a swallowed failure leaves:

- a delivery's message not queued: the row stays `pending`, and the sweep of
  part 2 queues it; until then it waits (ADR 0054, "Known limits");
- the status page's cached copy not dropped: the page shows the previous state
  until the entry expires (`PULSE_STATUS_CACHE_SECONDS`);
- a mail not queued (an invitation, a password or second-factor notice): not sent. The invitation
  stays `queued` until someone resends it (ADR 0050, "Known limits"); the password or the second factor
  changed (and, where the change ends them, every session ended), only the notice is missing.

**D6. Tests fail when work after a commit fails, unless they say they expect it.**
With D5, a callback that raises in a test (`django_capture_on_commit_callbacks`
with `execute=True`, or a real commit) is logged and the test would still pass. An
autouse fixture (`tests/after_commit_guard.py`, loaded by `tests/conftest.py`)
watches the `orgs.tenancy` logger and fails the test at teardown when an
`after_commit_failed` line was logged, unless the test is marked
`after_commit_may_fail` (registered in `pyproject.toml`).

| Option | Gives | Costs |
|---|---|---|
| Nothing | no code | a broken callback goes unseen by the suite |
| **A guard fixture and a marker** (chosen) | the suite fails as it did before D5; a test that means it says so | one fixture, one marker |
| A setting that raises in tests | the old behaviour in tests | tests run different code from production |

**Account notices are best effort.** The mails that tell a person of a change to
their account (the password changed, a second factor set up, removed, reset or a
recovery code used, an invitation) are queued after the commit. When
that queueing fails, the change stands and the mail is not sent: Pulse's ERROR line
is the only record, and no sweep finds it. Before, the request answered 500 and the
mail was lost just the same. A row per notice and a sweep, as deliveries have, would
make them as reliable as alerts, at the cost of a table and a job; the change itself
is in the account's activity (`/me/activity`) whether or not its notice was mailed.

### Consequences

- A request, task or command that committed answers what it would have, whatever
  fails after the commit. The failure is in the logs, at ERROR, with the
  organization.
- What happens before the commit is [ADR 0067](0067-without-redis.md)'s. Until it was
  built, with Redis stopped, a person's request failed at the rate limiter before any
  work started.

### When to revisit

- `after_commit_failed` lines outside known Redis or broker outages: a callback is
  broken, find it.
- An operator finds an `after_commit_failed` line for an account notice, or a
  customer asks why a password or second-factor change or an invitation was never mailed: a row per
  notice and a sweep.
- A callback that must not be lost (a payment, a contractual notice): it needs a
  row of its own and a sweep, as deliveries have, not an after-commit call.

## Part 2: the sweep

### Context

A delivery is a Postgres row, and its queue message is published after the commit
(ADRs 0006 and 0054). Nothing sends a row whose message is lost: the broker was down
at the commit, Redis was emptied or restarted without its file, a retry's publish
failed, or a worker died after its claim (messages are acknowledged early, ADR 0021).
The row stays `pending`, or `sending` past its lease, and holds back its incident's
ending for that destination.

Settled before this record: a sweep of old rows rather than late acknowledgement (late
acknowledgement covers neither the broker down at the commit nor Redis emptied, and
redelivers only after the broker's visibility timeout, an hour); every 60 seconds on
the `deliveries` queue; a `pending` delivery 2 minutes past due is taken as lost; at
most 1000 rows per organization and run of each kind, the oldest first, as
constants; an outage ends nothing by itself; `PULSE_DELIVERY_MAX_AGE_HOURS` (48)
read when it is used; `failed` (tried and refused) and `expired` (never tried, or
not again, in time) kept apart.

> Corrected on 2026-12-28: "an outage ends nothing by itself" was wrong. Until then a
> delivery whose worker had died ended when its next claim came after the retry window; now
> it is tried again ([ADR 0054](0054-delivery-per-destination.md), _A worker's death ends no
> alert_). An outage still ends a delivery that it leaves older than the age limit, and a
> receiver's or a mail relay's own outage ends one when it outlasts the retry window. So does
> a fault that kills each worker as it sends, after 20 of them, about 8 hours.

#### Why 48 hours, and the "delayed" mark

Written down on 2026-12-28 from the design of 2026-11-22 and the plan of 2026-12-10; until
then this record gave the value without its reason.

| Age limit of an unsent delivery | Gives | Costs |
|---|---|---|
| 48 hours for a delivery held because its destination is paused, 60 minutes for any other | no late alert after a technical outage | two rules; an outage of two hours loses alerts |
| **48 hours, whatever the delivery waited for** (chosen) | one rule; an alert outlasts a night or a day of the weekend without Pulse | after a long outage a receiver gets alerts up to two days old |

A destination's deliveries cannot be held today, so the refused option's first case does not
occur. (The hourly limit delays a delivery, for its place in the hour: it holds none back for
a pause.) The 48 hours are a setting, so that they can be raised during a long outage, and are
read when they are used, so that raising them applies to the deliveries already waiting. No
measurement stands behind 48, and why the setting stops at 168 hours isn't recorded.

The design of 2026-11-22 chose the 48 hours together with a "delayed" mark on every late
alert. What was built on 2026-12-14 is [ADR 0054](0054-delivery-per-destination.md)'s "What a
message says": more than 2 minutes after the event, Slack's line and a mail say "Sent 7
minutes after the event.", and each attempt words the incident as it is then. The reason
recorded: a late alert must not read as a current one. A webhook's body has no mark, because
its receiver reads the event's own times (`marked_late`, `notifications/messages.py`); it
also carries `incident_state`, the incident's state at the attempt.

The two endings were kept apart on 2026-12-10 for what each says: `failed`, the receiver kept
rejecting the delivery; `expired`, it never got through in time.

### Decision

The beat entry `sweep-deliveries` queues `notifications.tasks.sweep_deliveries` every
60 seconds. It runs `notifications.sweep.sweep` in each active organization
(`in_each_organization`), on the database's clock, and queues with
`deliveries.queue` what it finds. One INFO line per organization that had any,
`deliveries_swept: <n> overdue, <n> lease expired`, with `overdue`, `lease_expired`
and `duration_ms`. Nothing is logged when nothing was found.

**D1. What the sweep picks.** (a) *Overdue heads*: `pending`, `next_attempt_at` at
least 2 minutes past, and no delivery to the same destination with the same ordering
key and a lower sequence still `pending` or `sending`; oldest `next_attempt_at`
first. (b) *Lost leases*: `sending` with `lease_expires_at` past (the lease outlives
the attempt's hard limit, so its worker died); oldest first. Heads are queued first.
No filter on the destination's state: a producer can commit a `pending` delivery
after a switch-off skipped the pending ones (producers lock no destination, ADR
0054), and the claim ends it `skipped`. Heads leave out a delivery whose
notification a monitor's purge stripped (`content_purged_at`, ADR 0059): the purge
ends those, and one left waiting is never queued again.

| Option | Gives | Costs |
|---|---|---|
| Every overdue `pending` row | the simplest query | a delivery waiting behind one in retry would be queued every minute for up to the retry window, each message a claim and a `delivery_waits_for_order` line |
| **Heads only, plus lost leases** (chosen) | nothing is queued that the claim would refuse for its order; when the head ends, its followers are queued, and if that publish is lost the follower is a head at the next sweep | a NOT EXISTS per row, served by `ix_delivery_destination_order`; 1.2 ms on 10,000 deliveries, index scans only |

**D2. The sweep queues; the claim decides.** The sweep writes no row.

| Option | Gives | Costs |
|---|---|---|
| The sweep marks old rows `expired` in place | no message for a row that will not be sent | a second writer of a delivery's state with its own copy of the lock order, the takeover and the window-before-age rule; two paths that can disagree; not earlier in an outage, since the sweep runs only when the broker is up |
| **The sweep queues, the claim decides** (chosen) | one decider for every state change: the claim takes over an expired lease, counts the workers that died (until 2026-12-28 it applied the retry window), expires past the age limit, skips an unusable destination; a raised `PULSE_DELIVERY_MAX_AGE_HOURS` applies with no sweep code | one message and one claim per old row (rare); a row past its age whose `next_attempt_at` is in the future (a `Retry-After`, an hourly slot, the wait after a worker's death, at most 60 minutes) expires when due, not at the age limit exactly |

**D3. Back-pressure: the beat entry's message expires after 60 seconds.** The sweep
can queue a row whose message is still on its way.

| Option | Gives | Costs |
|---|---|---|
| A column saying when a row was last swept | exact | a migration, a write per swept row, one more state to explain |
| Read the queue's depth in Redis | knows the backlog | kombu's internal keys; ETA messages are not in the list |
| **`expires` 60 s, like the tick's, on the `deliveries` queue** (chosen) | a sweep that waited behind a backlog for over a minute is dropped unread, so the sweep runs only when the queue is short and never multiplies a backlog (a `deliveries` container stopped for an hour does not leave 60 sweeps to run); when it runs, a row 2 minutes overdue has no live message ahead of it (D9), so repeats are rare, and the claim makes each harmless | while the queue stays deeper than a minute, no sweep runs: a lost message waits until the backlog drains |

**D4. Bounds** (`notifications/sweep.py`): `OVERDUE` 2 minutes, `BATCH` 1000, and the
task's hard limit `SWEEP_TIME_LIMIT_S` 60 s, with no soft limit (its exception would
be caught by `in_each_organization`). They bound Pulse's own mechanics; the
operator's value is `PULSE_DELIVERY_MAX_AGE_HOURS`. A lost message is attempted at
most about 3 minutes after it was due (2 minutes overdue, then the next sweep
within a minute), plus its wait in the queue and any pacing.

**D7. A failed publish ends the batch.** `deliveries.queue` stops at the first
publish that raises and logs one WARNING, `delivery_publish_failed: <first id>, <n>
not queued`, with `not_queued` (the count) and `not_queued_ids` (up to 50). The rows
stay `pending`, and the sweep queues them.

| Option | Gives | Costs |
|---|---|---|
| A line and a traceback per id | each id named | a broker dropping during a sweep of 2000 rows logs 2000 tracebacks per organization |
| **Stop at the first failure, one line** (chosen) | one line per batch; the broker is not asked again while it is down | a one-off failure delays the rest of that batch by up to 3 minutes |
| A broker health check before publishing | no failed publish | a round trip on every publish |

> Amended on 2026-12-29 by [ADR 0067](0067-without-redis.md) (_What opens the breaker_): the api
> publishes up to 100 messages at once, and stops at the first hundred that fails. `not_queued`
> then counts that whole hundred, though Redis may have taken some of it.

**D8. Where it lives**: a module of its own, `notifications/sweep.py`, and a thin
task in `notifications/tasks.py`, the shape of the tick. The state machine stays in
`deliveries.py`: `queue()` stops at a failed publish and returns how many it
queued (D7), and a claim refused for pacing or a busy lock writes
`next_attempt_at` (D9).

**D9. One live message per delivery.** A claim refused for pacing (another
delivery to its destination in flight, or `concurrent_deliveries` of the
organization's) or for a busy claim lock queues its message again in 2 s
(`AGAIN_IN_S`). Left unwritten, such a row kept its old `next_attempt_at`: each
sweep took it for lost and queued another message beside the live one, and each
copy looped in turn, so a delivery paced for k minutes had about k messages, each a
claim every 2 s on the organization's claim lock. The claim now sets
`next_attempt_at` to its own time when it refuses for pacing, under the row lock it
already holds; after a busy lock, a transaction of its own does the same, and
leaves a row another transaction holds to that one. A `pending` row 2 minutes past
its `next_attempt_at` then has no message on its way, whatever refused it last.

| Option | Gives | Costs |
|---|---|---|
| The sweep leaves out heads the claim would pace: a destination with a live lease, an organization at `concurrent_deliveries` | no write | a second copy of the pacing rule to keep in step with the claim's; a sweep that runs between one attempt ending and the next claim still queues every paced head again; busy refusals not covered |
| A token per message on the row; a message that is not the row's latest does nothing | exact for every message | a migration, and the sweep writes every row it queues |
| **The refusal writes `next_attempt_at`** (chosen) | the sweep's one premise, "overdue means no message is coming", holds for every refusal; no new state; in the delivery log a paced delivery's `next_attempt_at` is when it was last refused, seconds ago, and it is tried 2 s later | one UPDATE per paced claim, every 2 s per paced delivery (the claims already ran that often); a short transaction per busy refusal |

Also:

- The retry window counts from a cycle's first attempt (ADR 0054). A delivery never
  tried before an outage gets its whole window afterwards; one tried before it is
  past its window at its next attempt, and a temporary failure then ends it
  `failed` (`retry_window_ended`). So does one whose worker died in the outage: it gets
  that attempt too (2026-12-28). One older than `PULSE_DELIVERY_MAX_AGE_HOURS` ends
  `expired` (`not_sent_in_time`) with no further attempt.
- One organization failing is logged at ERROR, as by every loop over
  organizations, and the others are swept; the task then fails naming it.
- Rolling back: beat and the workers roll back together (one image). A beat of
  this release queuing `sweep_deliveries` to a worker of the previous one would be
  dropped as an unregistered task, and nothing else changes: no migration, no
  setting.

### Consequences

- A delivery whose message was lost is sent, taken over, skipped or expired within
  about 3 minutes of being due, once the broker and the `deliveries` container are
  up. Alerts are delayed, not lost, while Redis or the broker is down.
- Checks missed during an outage are not recreated: no row records them.
- Per organization a minute: the database's clock and two SELECTs, plus one to
  read the destinations' types when it queues: four queries when it finds rows,
  three when it finds none, however many rows.

### Known limits

- A lost message is sent up to about 3 minutes after it was due, plus its wait in
  the queue, not at once.
- While the `deliveries` queue stays more than a minute deep, no sweep runs: lost
  messages wait until the backlog drains. The work ahead is still being done.
- A delivery past its age limit whose `next_attempt_at` is in the future expires
  when due (up to 60 minutes later), not at the limit exactly.
- A transient failure of one publish leaves the rest of its batch for the sweep.
- Nothing runs while the broker is down: not checks, not deliveries, not the
  sweep. A delivery made meanwhile is attempted after the return.
- The sweep can queue a delivery whose message was only slow: the claim finds it in
  flight, ended or not due, and the receiver gets no repeat from it.
- A `sending` delivery whose lease ran out, and whose takeover keeps finding the
  claim lock busy, is queued again by each sweep until a claim gets through: a busy
  refusal writes only `pending` rows (D9). That needs the organization's claim
  lock held over 2 s at every try for a whole minute.

### When to revisit

- `deliveries_swept` lines more than a few times a day outside known outages:
  messages are being lost for a reason to find.
- The `deliveries` queue staying deeper than a minute, which keeps the sweep from
  running: a column saying when a row was last swept, and no `expires`.
- A sweep whose `duration_ms` passes 10 s: a batch per run across organizations
  instead of per organization.
