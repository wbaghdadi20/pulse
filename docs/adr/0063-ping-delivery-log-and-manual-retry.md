# 63. Ping, delivery log and manual retry: the delivery log is the dead-letter record

- Status: accepted; built in parts. The delivery log and a monitor's alerts on
  2026-12-15; a destination's ping and health (D3 to D5) on 2026-12-15; the manual
  retry (D6 to D8, D10, D15) on 2026-12-17. That the delivery log is Pulse's dead-letter queue,
  with no queue or service added, was decided with the phase 2 plan on 2026-12-10;
  the engineering choices below are this ADR's.
- Builds on: [ADR 0011](0011-keyset-pagination.md) (keyset pages),
  [ADR 0036](0036-visibility-inside-an-organization.md) (who reads what),
  [ADR 0039](0039-limits-as-data-and-api-keys.md) (API keys),
  [ADR 0046](0046-destinations.md) (destinations, what is shown of them),
  [ADR 0054](0054-delivery-per-destination.md) (deliveries, attempts, reasons).

## Context

Since ADR 0054 every alert is a notification, one delivery per destination, and one
`delivery_attempts` row per try, with a reason code for what was not sent. No route
shows them: an admin of acme asked "did on-call get the alert at 03:12?" has to read
the worker's log. A delivery that ended `failed` or `expired` cannot be found from
the API, and a wrong URL shows only at the next incident.

## Decision

### What is read, and by whom

- `GET /t/<slug>/deliveries/`: every delivery, newest first, filtered by
  `destination`, `status`, `kind`, `from` and `to` (on `created_at`, `to` left out,
  each time with its offset). Each item says where it went (the destination's `id`,
  `name`, `layer` and `type`), its status and reason, its attempt count, the last
  status code and error, when it was sent and who accepted it (`confirmed_by`), when
  it is tried next (`next_attempt_at`), when its retry window ends (`retry_until`) and
  when it is given up as not sent in time (`expires_at`).
- `GET /t/<slug>/deliveries/<id>/`: the item, every attempt in number order
  (`attempt_list`), and its `cycles` (D10).
- Each item also names the monitor it is about (`monitor_id`, from its
  notification's `group_key`, `monitor:<id>`) and when a purge of that monitor
  removed its content (`content_purged_at`): after the purge a reader shows it as
  "deleted monitor <id>" (ADR 0059).
- `GET /t/<slug>/monitors/<id>/alerts/`: a monitor's alerts, newest first, each with
  `routed` and its deliveries: the destination's `name` and `layer`, never its URL or
  address.
- Rows are not copied anywhere: the log is the `deliveries` and `delivery_attempts`
  tables, read in a fixed number of queries (a page of the log is one; a delivery
  with its attempts and cycles three; a page of alerts three, with the monitor's).

### What is sent again, by hand

- `POST /t/<slug>/deliveries/<id>/retry/`, by an owner or admin: 202
  `{"id", "status": "pending"}`, then the `deliveries` worker sends it as any
  delivery (`notifications/resend.py`).
- The row starts a new cycle: `pending`, due now, its age counted from now (so an
  `expired` one is not expired again at once), a new retry window from its first
  attempt; `reason`, `last_error`, `last_status_code` and the cycle's count
  cleared. Its attempts stay, their rows untouched, and the next is numbered after
  them; its `delivery_id` (`webhook-id`) is the same, so a receiver that saw it
  drops the repeat.
- Each retry writes a `delivery.retried` audit entry: the cycle that ended, by its
  codes and counts, never its error text. At most
  60 retries an organization a clock hour (`manual_retries_per_hour`, counted in
  Redis with a key that carries the schema); Redis down answers 503.

### What is sent to test a destination

- `POST /t/<slug>/destinations/<id>/ping/`, by an owner or admin: 202, then one
  message from the `deliveries` worker through the destination's own sending
  (`notifications/ping.py`). A new destination is tested once after its creation
  commits.
- Every destination answer shows the last test (`last_ping`) and its `health`.

### D1. Who may read the log: the destinations' action

The log's two routes take `Action.MANAGE_DESTINATIONS`, as every destination route:
owners and admins, behind a second factor where that is enforced (`MFA_ACTIONS`),
never an API key (`KEY_NEVER`). The role's 403 comes before any lookup or query
string. A member gets 403.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **The destinations' action (chosen)** | No change to the policy tables. An attempt's target is a destination's shown URL or a mailbox's address, which only owners and admins read today, and keys never read people's addresses | Members cannot see deliveries until personal destinations give them some of their own |
| New actions (`SEE_DELIVERIES`, later `RETRY_DELIVERY`) | Finer | New rows in the policy, second-factor and key tables with nothing yet that needs the difference |

The alerts route takes no action of its own: whoever reads the monitor (every member
and key, ADR 0036) reads its alerts, which name destinations and never where they
point. Their `last_error` is a code or a status. A mail the relay refused for good
(`email_rejected`) shows its reply code only. The relay's words stay in the log, with
every address in them replaced, because they can still name a mailbox's local part
or its domain alone. Moving the log's 403 for members to 200 for the deliveries to their own
destinations later is an addition, not a break.

### D2. Newest first: a sibling of the keyset pages

`core.pagination.BeforeIdPagination`: `?before=<id>&limit=` (20 by default, at most
100), the next page in `next`, 400 for a `before` that is not an id of 1 or more.
It shares the `limit + 1` row and the `next` link with `AfterIdPagination` through
one private base class.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **A sibling class (chosen)** | Each reads straight: one parameter, one order | Two small classes |
| A direction flag on `AfterIdPagination` | One class | Two meanings in one class, a flag at every caller |
| limit and offset | What invites and keys use | Rows added while a client pages (every alert adds some) repeat or skip rows |

### D3. Health: the last outcome, and since when

Columns on `destinations`: `last_outcome` (`ok`, `failed` or blank), `last_outcome_at`,
`last_outcome_reason` and `health_since`, with a check that untested has no times and
an outcome has both. The answer is `health`: `state` (`working`, `failing`,
`untested`), `since`, `observed_at` and `reason`.

- Every recorded attempt writes it, in `record`'s transaction, after the lease check;
  every test writes it. A takeover (`lease_lost` says nothing about the receiver) and
  a claim that ends a delivery without an attempt (`expired`, `skipped`) do not.
- `reason` is the final reason's code when the attempt was final, else the attempt's
  error: a code or a status, never a relay's words. A failure on Pulse's side
  (`relay_unavailable`, `mail_off`, `rate_limited`, `send_failed`, `cannot_decrypt`)
  is `failing` with that reason: health answers "did it work the last time Pulse used
  it", and the reason says whose fault.
- An older outcome never replaces a newer one (`last_outcome_at` compared on the
  database clock), and `health_since` moves only when the state changes.

| Option for `since` | Gives | Costs |
| ------ | ----- | ----- |
| The time of the latest outcome | The ticket's one field | Named `since` but not when the state began: "failing since 10:05" would move at every failure |
| **When the state began, plus `observed_at` (chosen)** | Both questions answered: how long it has failed, and when it was last tried | One more column |

### D4. `record` locks the destination for update

`record` now writes the destination, so it takes it `FOR NO KEY UPDATE` instead of
`FOR SHARE`; the order is unchanged (claim lock, destination, deliveries, attempts),
and ADR 0054's "Lock order" says so.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **A stronger lock in `record` (chosen)** | Two records of one destination at once (two leases after a takeover) queue instead of deadlocking, each holding a share lock and waiting for the other's to update | A claim of another delivery to that destination waits for a record's short transaction |
| A `destination_health` table, upserted | No lock on the destination | One more table, and a join in every destination answer |
| Health derived on read from the newest attempt | No writes | A scan of `delivery_attempts`, the largest table, per destination listed, and tests would still need columns |

### D5. A test is one message through the type's own sending

`notifications.tasks.ping_destination(destination_id, ping_id)` on the `deliveries`
queue, with the hard time limit of the destination's type. It reads the destination
again and skips one deleted or inactive since; it sends through the same strategy as
a delivery (the same address checks, signature, timeout and mail limits) and writes
`last_ping_*` and the health in one short transaction under the destination's lock.

- A webhook receives `{"version": 1, "event": "ping", "delivery_id": <ping id>,
  "organization_id", "organization", "destination_id", "sent_at"}`, signed; Slack
  `Pulse test for destination <name>`; a mailbox a mail with the subject
  `[Pulse] test for destination <name>`, counted as an alert mail. Since 2026-12-26 the
  webhook's body also has `routed`, whether an enabled route names the destination when
  the test is sent; while none does, Slack's line and the mail say so and how to add one
  ([ADR 0070](0070-alert-routes.md)).
- The ping id is new for each test and is also the `webhook-id`. It is logged, never
  stored: a test makes no notification, delivery or attempt.
- Limits per destination, as `orgs.limits` defaults: 1 a clock minute and 10 a clock
  hour (`destination_pings_per_minute`, `destination_pings_per_hour`), counted in
  Redis with keys that carry the schema, the minute first. Redis down answers 503.
  The test at creation is not counted.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **A task of its own, writing on the destination (chosen)** | No row in the delivery log for a test; no retry; the request never waits on a receiver | A lost publish loses the test: nothing records it |
| A delivery of a `ping` notification | The log and retries for free | Tests mixed into the dead-letter record, paced and ordered with alerts, and retried for 30 minutes |
| Sending in the request | The answer says at once whether it worked | A request held for up to the type's timeout, and an outbound call from the API process |

### D9. `fallback` and `fallback_used`: always false until fallback routes

The item's `fallback` and the alert's `fallback_used` are in the answer now, always
`false`, with no column behind them. Fallback routes add the column and point the
fields at it, an addition.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **Constant `false` (chosen)** | Clients read the field from the start; nothing is stored that nothing writes | A field that cannot be true yet, said in its description |
| A `fallback` column now | The field reads a row | A column no code writes |
| No field until fallback routes | Nothing that is always false | The ticket's question "was a fallback used" has no field to answer it |

Amended 2026-12-26: both read `deliveries.fallback` now, and an alert says what was
decided in `fallback` ([ADR 0070](0070-alert-routes.md), "The fallback").

### D11. `confirmed_by`: who accepted a sent delivery

Each strategy declares it: `receiver` for a webhook and Slack (their 2xx), `relay`
for email (the relay took it; whether the mailbox got it is never known). It is set
only on a `sent` delivery, null otherwise. Data on the strategy, so no reader asks
which type it holds.

### D12. `routed` on an alert

`true` when its notification has at least one delivery; `false` when it has none,
which is not a failure (the organization had no usable destination); `null` for an
alert from before deliveries, which has no notification and went to the server's
webhook. `false` there would claim it was not sent.

### D13. Two indexes for the log

- `ix_delivery_not_sent`: `id` descending where `status` is `failed`, `expired` or
  `skipped`: the dead-letter filter, newest first, without reading the sent ones.
- `ix_delivery_created`: `created_at`: the `from` and `to` filters; the deliveries'
  retention will use it too.
- Built `CONCURRENTLY` in a non-atomic migration (`core.migration_operations`), so
  producers' inserts never wait for the build. `?destination=` uses
  `ix_delivery_destination_recent` (ADR 0054); `?status=sent` reads by `id`
  descending.

### D14. The detail's attempts are `attempt_list`

The ticket names the detail "the item plus `attempts`", while the item's `attempts`
is the count.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **`attempts` stays the count, the list is `attempt_list` (chosen)** | One field, one type, in every answer; the detail is the item with more fields | A name the ticket did not use |
| `attempts` is the list in the detail | The ticket's name | One field with two types; a typed client cannot treat the detail as an item |
| Rename the count | The list gets `attempts` | The count's name differs from the alerts view's and the ticket's item |

### D6. A retried opening brings its ending

An incident's opening sent again must not leave its receiver without the ending
(ADR 0054: nobody told "broken" is left without an ending). In the retry's
transaction, for the deliveries after it in its order (the same destination and
ordering key):

- an ending `failed` or `expired` is re-armed the same way, with its own
  `delivery.retried` entry by `system` (ADR 0044, D9: a consequence of the
  person's act, whose entry lists it in `endings_rearmed`);
- when the incident has ended but this destination has no delivery of the ending
  (its opening was never tried, so it was owed nothing then), that delivery is
  made, `pending`, aged from now, listed as `ending_made`;
- a `skipped` ending stays skipped: it was cancelled on purpose (a destination
  switched off, or deleted then restored).

The ending then waits behind the opening by the order rule and is queued when the
opening ends. The opening itself, rendered at its attempt, says the incident ended
(ADR 0054, "What a message says").

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **Re-arm or make the ending (chosen)** | "The resolved follows" in every case | One request changes two deliveries, with two entries |
| The opening only | One row per request | A webhook consumer that closes its ticket on `incident.resolved` never gets one |
| 409 while the ending is unsent, asking for its retry first | No cascade | Two calls, and the order trap moves to the client |

### D7. What refuses a retry, and in which order

Checked once before the count, so a refused retry spends none, then again under
the locks (D8):

1. 404: no delivery of this organization has the id.
2. 404: its destination is deleted, purged or not (it is listed, but there is
   nowhere to send it); a delivery that is also stripped gets this one.
3. 409 with `code`: `in_progress` (`pending` or `sending`), `already_sent`,
   `not_retryable` (`skipped`), `content_purged` (a monitor's purge removed what it
   said, ADR 0059), `destination_inactive`, `superseded` (a later delivery of its
   order to this destination is `sending` or `sent`: "opened" would arrive after
   "resolved").
4. 429 `manual_retries_per_hour`; 503 when Redis cannot count.

The role's 403 comes first, before any lookup, as on every destination route. A
retry refused only under the lock (its state changed between the two checks) has
spent a count.

### D8. Locks: the claim's order, no advisory lock

The retry takes the destination `FOR SHARE`, then every delivery of its order
`FOR NO KEY UPDATE` in id order, then reads its notification by a statement of its
own (a purge that held the rows has committed by then; a row joined to the locked
ones could be its old version), then decides and writes with the condition
`status IN (failed, expired)`.

- A claim of the ending holds its row: the retry waits, then sees it `sending` and
  answers `superseded`. A retry that holds the rows first: the ending's claim waits,
  then finds the opening `pending` and waits for it.
- A switch-off or deletion holds the destination `FOR NO KEY UPDATE`: the retry
  waits, then refuses. One that comes after the retry ends its `pending` row
  `skipped` (`skip_pending`).
- Two retries of one delivery: the second waits, then answers `in_progress`.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **Row locks over its order (chosen)** | Waits only for the rows it changes | Each race needs its own test (`test_retry_races.py`) |
| The organization's claim lock | Also correct | Every retry waits behind every claim of the organization |
| The conditional update only | No lock | A claim of the ending and the retry both pass their checks, and "opened" can follow "resolved" |

### D10. Cycles, read from the audit entries

A delivery's `cycles` are the attempts between two manual retries and how each set
ended (`first_attempt`, `last_attempt`, `ended_status`, `reason`, `error`,
`retried_by`, `retried_at`), oldest first: one per `delivery.retried` entry, whose
`before` holds the cycle's `status`, `reason`, `last_status_code`, `cycle_attempts`
and `attempts` (the last attempt's number), then the cycle running now, read from the
row. An ended cycle's `error` is its last attempt's (`delivery_attempts.error`). A
cycle with no attempt names none and shows no error, and the running one has no
`ended_status` while it waits. No table is added; one query reads them all.

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **The audit entries (chosen)** | Nothing new stored; the entry records the change anyway | The history is as long as the audit log's retention |
| Attempts split by time against the entry's `at` | No reading of `changes` | Depends on two clocks agreeing |
| A `delivery_cycles` table | Its own retention | A table and a writer for what the entry already holds |

The ended cycle's error:

| Option | Gives | Costs |
| ------ | ----- | ----- |
| **Its last attempt's (chosen)** | The entry holds ids, codes, counts and times only, as the purge's allowlist (ADR 0059): the purge clears the attempt's error, and nothing of it is left behind | A cycle that ended with no attempt of its own (expired while it waited, after `rate_limited`) shows no error; its `reason` says how it ended |
| The delivery's `last_error`, copied into the entry | The exact value the row held | A relay's words outlive the purge in `audit_events` until audit retention: against "only the allowlisted fields remain" |
| Copied, and blanked in the entries by the purge | The exact value until the purge | The purge rewrites audit entries, which nothing else does |

### D15. A stripped delivery shows the allowlist only

Once a purge stripped a delivery (its monitor's, `content_purged_at`, or its
destination's, `purged_at`), its cycles show neither the ended cycle's `error` nor
who retried it (`retried_by` null): the purge cleared the attempts' errors and
removed the same kind of value as the person (`closed_by`) from the rows, and the log
answers what the purge left (ADR 0059, "Delivery history after a purge"). Who retried
stays the entry's actor, as in every audit entry.

### Outcomes

One table for every reader (README, _The delivery log_, has the same):

| What became of it | Status | `reason` or field |
| ----------------- | ------ | ----------------- |
| Accepted | `sent` | `confirmed_by`: `receiver` or `relay` |
| Refused, or never accepted in its window | `failed` | `receiver_refused`, `receiver_auth_refused`, `redirect_refused`, `slack_rejected`, `email_rejected`, `blocked_address`, `cannot_decrypt`, `send_failed`, `retry_window_ended`, `rate_limited` |
| Not sent in time | `expired` | `not_sent_in_time` |
| Cancelled | `skipped` | `destination_deleted`, `destination_inactive`, `monitor_deleted`, `organization_was_deleted` (a removed member's comes with personal destinations) |
| Not routed | no delivery | `routed` `false` on the alert |
| Superseded: not a state, a refused retry of "opened" after its ending was sent | unchanged (`failed` or `expired`) | 409 `superseded` from `POST .../retry/` |

### What is kept, and for how long

The delivery log is the dead-letter record: a `failed` or `expired` delivery stays,
with its attempts, until the deliveries' retention removes it (not built yet: until
then, kept), or its organization is purged. A deleted monitor's purge does not
remove its deliveries (the owner's decision, 2026-12-16; ADR 0059, "Delivery
history after a purge"): they stay listed, filters, pages and details working with
no monitor row, stripped of the alert's content, the last error and each attempt's
error and shown target. Their notification's `group_key` (`monitor:<id>`) still
says which monitor they were about (`monitor_id`). The manual retry refuses a
delivery of a stripped notification with 409 `content_purged`, and one to a
deleted destination with 404 first.

## Consequences

- An owner or admin answers "did on-call get it, who accepted it, when, why not, is
  it tried again" from the API alone.
- Nothing is written by the log's reads. A destination gains its health and last
  test columns (D3), written by attempts and tests.
- A receiver may see a delivery twice: once before it failed, unrecorded (a lease
  lost), and again after a manual retry, with the same `webhook-id` (ADR 0054, "At
  least once").
- `next_attempt_at` can be later than `retry_until`: a receiver's `Retry-After`
  longer than the window is waited for once (ADR 0054). Both are shown as they are.

## Known limits

- `fallback` and `fallback_used` are false until somebody can make a fallback route
  ([ADR 0070](0070-alert-routes.md)).
- Members get 403 on the delivery log until personal destinations.
- A deleted monitor's alerts are not listed until it is restored.
- Alerts from before deliveries show `routed` null and no deliveries.
- Deliveries are kept until their retention is built, a purged monitor's too,
  stripped (above).
- A test does not wait for the destination's pacing: it may reach a receiver beside
  a delivery.
- Fixed windows allow two tests within seconds across a minute's boundary (ADR
  0016).
- A lost publish of a test is not retried: the 202 stands and nothing records it.
- A failure on Pulse's side (the relay down, the mail hour full) shows the
  destination `failing`, with that reason.
- The test at a destination's creation is not counted; a new URL is not tested by
  itself. With no limit on how many destinations an organization makes, an owner
  or admin can have Pulse post the test body to any public host, or mail any
  address, once per destination made: bounded by the API's throttle per address
  and, for mail, `emails_per_hour` (SECURITY.md, _Testing a destination_).

- A retry refused only under the lock (its state changed since the first check)
  has spent a count.
- `cycles` come from the audit entries: once audit retention is shorter than the
  deliveries', the oldest cycles are no longer shown; their attempts stay listed.
- A `skipped` ending is not re-armed: its opening is sent again alone, and says the
  incident ended.
- An opening that expired untried, retried in the instant its incident's ending is
  inserted, may get no ending: neither transaction sees the other's row. The
  opening, rendered at its attempt, still says the incident ended.

## When to revisit

- Members need to see deliveries to their own destinations: personal destinations
  add them to the log's read.
- The log's time filter is measured slow past a few million deliveries in one
  organization: a `(created_at, id)` keyset.
- A client asks for the dead-letter view alone across organizations: an operator
  command, not this API.
- 429s with `destination_pings_per_minute` or `_per_hour` in the logs during real
  setup work: raise the limits, per organization once limits are per organization.
- An admin asks for a test when a URL changes: queue one from `change_destination`
  as creation does.
- Destinations made and dropped to send tests (many creations in an organization
  with few destinations alive): count the creation test against the organization,
  or limit destinations per organization in `orgs/limits.py`.
- Health flapping between `working` and `failing` confuses readers: show the last
  few outcomes, not the last one.
- More than a few manual retries a month of deliveries that failed at the end of
  their window (ADR 0054 names the same signal): a longer retry window.
- Audit retention set shorter than the deliveries': store each cycle on the
  delivery.
- 429s with `manual_retries_per_hour` during a real recovery: raise it, per
  organization once limits are per organization.
