# 68. Replacing a webhook's secret, planned or immediate

- Status: accepted, built. That rotation happens only when the customer asks, never
  forced and never started by Pulse, was decided on 2026-11-22; planned and immediate
  rotation, without a pause, with the phase 2 plan on 2026-12-10. The engineering
  choices below are this ADR's.
- Builds on: [ADR 0046](0046-destinations.md) (sealed credentials, the operator's key),
  [ADR 0054](0054-delivery-per-destination.md) (the retry window, and what may wait past it),
  [ADR 0074](0074-standard-webhooks.md) (Standard Webhooks: the signature's list, the secret's format),
  [ADR 0062](0062-unsent-deliveries.md) (the sweep), [ADR 0044](0044-audit-log.md).

## Context

A webhook's secret could not change: after a leak the only way out was to delete the
destination and make another, which loses its delivery history. Pulse and a receiver
cannot switch at the same instant either: without an overlap, the alerts sent between
the two switches are refused. Acme's secret in a public repository lets anyone forge
"resolved" alerts to its on-call: it must stop counting now, and the alerts raised while
Acme updates its receiver must still arrive.

## Decision

`POST /t/<slug>/destinations/<id>/rotate/` with a `mode`, for the owner and admins, with
a recent password. The new secret is in that answer only.

```mermaid
stateDiagram-v2
    one: one secret signs
    two: two secrets sign
    [*] --> one
    one --> two: planned
    two --> two: planned, refused (409)
    two --> one: completed, immediate, or 24 hours later
    one --> one: immediate
```

### A planned rotation

The overlap is Standard Webhooks' own: one `webhook-id`, one `webhook-timestamp`, and in
`webhook-signature` one `v1,<base64>` per secret, separated by a space, the new secret's
first. A library of that name accepts the request with either secret, so a receiver needs
no code for a rotation and never has to hold both.

| Option | Gives | Costs |
|---|---|---|
| **24 hours of two signatures, fixed (chosen)** | No alert is refused while the receiver switches; nothing to choose or validate | A receiver not switched in a day refuses from then on |
| An overlap the caller chooses | Fits any receiver | One more value to validate and explain, and long overlaps left open |
| No overlap | One secret at any time | Alerts refused between the two switches |

- **One planned rotation at a time**, below.
- **Its end is compared at each attempt**, with the attempt's own time on the database's
  clock. The next sweep erases it, but signing never waits for that. An alert that waited
  past the end is signed with the new secret only.
- **The previous secret has its own columns**, `previous_secret_ciphertext`,
  `previous_key_id` and `previous_secret_valid_until`, all or none
  (`ck_destination_previous_secret`). Inside the sealed credentials it would need no
  migration, but the sweep would have to open and seal every row to find the ended ones.
- **A previous secret that no key opens is logged and left out** of the signature. The
  receiver may have switched already; ending the delivery `cannot_decrypt` would lose it.

### A second planned rotation during the first

Until the overlap ends the receiver may hold only the old secret. A second planned rotation
that destroyed it would refuse the alerts a planned one exists to protect. So it is refused:
`409` `rotation_in_progress`, with `previous_valid_until`, the time another can begin
(decided on 2026-12-29). An immediate rotation is always possible.

| Option | Gives | Costs |
|---|---|---|
| **Refused until the overlap ends or is completed (chosen)** | A planned rotation never has an alert refused, whoever asks again; at most two secrets | A planned rotation whose answer was lost needs an immediate one, or a day |
| The older secret destroyed | Always possible | The second planned rotation is an immediate one for the receiver, without saying so |
| Several previous secrets | Always possible, nothing refused | Each is one more secret that can forge, and one more signature; it needs a limit all the same |
| A limit on rotations per hour or day | Bounds a script | A number nobody can justify, and two rotations under it still destroy a secret in use |

Elsewhere (read on 2026-12-29): Kit answers
[409 while a rotation's window is open](https://developers.kit.com/api-reference/webhooks/rotate-a-webhook-endpoint-secret),
unless forced; AWS Secrets Manager
[returns an error while a rotation is in progress](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_RotateSecret.html).
Bird keeps up to [5 valid secrets](https://bird.com/en-gb/docs/api/reference/rotate-webhook-secret), then
refuses too.

**What holds it.** The database holds "at most one previous secret": a row has room for one,
all or none (`ck_destination_previous_secret`). "Not before its end" compares a row with what
it was, which a constraint cannot do. It is judged under the row's lock, on the database's
clock read once the lock is held, by `rotate_secret`, the only code that writes a previous
secret; the sweep and a completed rotation only erase one. A trigger could hold it as well. It would guard against no
writer that exists, and be a second copy of the rule in every organization's schema.

### Completing a planned rotation

`DELETE /t/<slug>/destinations/<id>/previous-secret/` says that the receiver has the new
secret: the old one is erased now, not at its end, and another planned rotation can begin.
It answers `204`, also when no old secret signs. An immediate rotation is not the same: it
changes the secret again, and the receiver with it.

| Option | Gives | Costs |
|---|---|---|
| **A call that ends the old secret (chosen)** | A team that switched in an hour does not leave the old secret able to forge for 23 more | One more route and audit action; called too early, the receiver refuses |
| Only the 24 hours | Nothing to build | "Completed" does not exist, and the old secret always signs for the whole day |
| Pulse completes it when the receiver accepts | No call | It cannot know: a request carries both signatures, and the answer does not say which one matched |
| A third `mode` of `rotate` | No route | The one answer of `rotate` that makes no secret |

Kit has the same call beside its 409,
[`revoke_previous_secret`](https://developers.kit.com/api-reference/webhooks/revoke-the-previous-webhook-endpoint-secret).
It is a `DELETE`, as a monitor's contact is cleared. It needs no recent password
(ADR 0035): it adds no receiver and answers no secret, and whoever may call it can already
switch the destination off without one. It is audited as `destination.rotation_completed`.

### An immediate rotation, after a leak

| Option | Gives | Costs |
|---|---|---|
| **The old secret destroyed at once, sending goes on (chosen)** | The leak is closed at once; refused alerts are retried for `PULSE_DELIVERY_RETRY_MINUTES` from their first attempt, then `failed`, to be sent again by hand (one exception, below) | An alert waits, or fails, until the receiver has the new secret |
| The same, with deliveries held until someone resumes | Nothing is refused meanwhile | A forgotten resume silences the destination; deferred |
| Delete and make another, as before | Nothing to build | Loses the history |

- **Pulse stops signing; it cannot make the receiver refuse.** Whoever runs the receiver
  removes the old secret there.
- **The time for retries is the alert's, not the rotation's.** A refusal after a rotation is
  one like any other (ADR 0054), so it is counted from the alert's first attempt:

  | The alert, when the secret is replaced | What it has, if the receiver still refuses |
  |---|---|
  | not yet tried, however long it waited | the whole window, from its first attempt |
  | tried 20 minutes ago | the 10 minutes left of the default 30 |
  | tried, and held past its window by a `Retry-After`, the hourly limit or a worker that died | one attempt, then `failed` |

  Each is a test. A rotation has no retry behaviour of its own. Whether the window is the
  right one is open, and a question about every delivery, not about rotations: it is not
  settled here. Once `failed`, an alert can be sent again by hand, with a whole window.
  One cannot: an incident's opening whose ending was sent to this destination, or is being
  sent. The retry answers `409` `superseded`, since the opening would arrive after it
  (ADR 0063). After a leak that is an opening that failed before the receiver switched, and
  an ending it then accepted: the receiver never gets the opening, and the delivery log
  shows it `failed`.
- **An attempt already claimed can still go out signed with the old secret.** It cannot be
  called back. When it is recorded, and for a test too, the secret it was signed with is
  compared with those the row holds, and `signed_with_destroyed_secret` is logged.
- **Someone who cannot wait for the receiver** sets the destination `inactive`: what is
  pending is skipped, and no attempt starts after that commits (ADR 0046).
- **A Slack or webhook URL is rotated by changing it** (`PATCH` with `url`): the URL is
  the credential, and a change is already immediate.

### Two changes at once

A rotation locks the destination's row (`FOR NO KEY UPDATE`) and opens the credentials
under that lock, so two rotations run one after the other and each keeps the newest URL:

| First | Second, which waited | Result |
|---|---|---|
| planned | planned | the second is refused, with the first's end |
| planned | immediate | the immediate one's secret alone |
| immediate | planned | both are made: the immediate one left no previous secret |
| anything that holds the row past the overlap's end | planned | it begins: the end is judged once the row is held |
| the end of the old secret | planned | it begins |
| the sweep, erasing the ended secret | planned | it begins, and keeps its own previous secret |
| planned, after the end | the sweep | the sweep passes the row over, and later finds nothing ended |

A URL change judges its URL before it takes the lock. It therefore reads the secret again
under the lock: the one it read first may have been destroyed by a rotation meanwhile,
and writing it back would revive a leaked secret.

### The operator's key

A model declares a tuple of encrypted columns (`ENCRYPTED`), so `make reencrypt-secrets`
moves a previous secret with the credentials of its row, in one batch and one operator
event, and `make check-secrets` names the column that does not open. The steps:
[docs/CONFIGURATION.md, _The secrets key_](../CONFIGURATION.md#the-secrets-key).

### The values, and what they rest on

Measured on 2026-12-26 on a development machine (Python 3.14, Postgres 16), a 1 KB body.

**The overlap: 24 hours.**

- *No lower bound comes from Pulse.* Every attempt is signed when it is made, always with
  the current secret; no request made earlier is stored and sent later. So an alert may
  wait longer than the overlap: up to 60 minutes for a `Retry-After`, about 8 hours while
  its workers die, up to `PULSE_DELIVERY_MAX_AGE_HOURS` (48; 168 at most) for the hourly
  limit or an outage of Pulse. A receiver that switched within the overlap accepts it; one
  that did not refuses it as it refuses every new alert. What needs the overlap is the time
  a team takes to install a secret.
- *Upper bound, a judgement.* Until the overlap ends, whoever holds the old secret can
  still forge an alert. Each extra day is a day more of that.
- *Elsewhere.* Stripe lets the caller keep the old secret
  [up to 7 days](https://docs.stripe.com/webhooks), with one signature per secret; the
  Standard Webhooks specification asks for an overlap and names no length. Neither says
  why, so neither sets the value here.
- *Assumption: a team that asks for a rotation can install a secret within a day.* A
  rotation is asked for by the people who will install it, so they choose the day. It is
  not measured: no customer has rotated yet. To check it, in an organization's schema, this
  lists the alerts refused after a planned rotation's overlap ended:

  ```sql
  SELECT d.destination_id, count(*), min(a.started_at), max(a.started_at)
  FROM delivery_attempts a
  JOIN deliveries d ON d.id = a.delivery_id
  JOIN LATERAL (
      SELECT e.changes FROM audit_events e
      WHERE e.action = 'destination.rotated' AND e.target_type = 'destination'
        AND e.target_id = d.destination_id AND e.at < a.started_at
      ORDER BY e.id DESC LIMIT 1
  ) r ON r.changes->'mode'->>'after' = 'planned'
  WHERE a.status_code IN (401, 403)
    AND a.started_at >= (r.changes->'previous_valid_until'->>'after')::timestamptz
  GROUP BY d.destination_id;
  ```

**Two live secrets at most.** One must be the receiver's, one its successor. A third would
serve only someone who begins a second planned rotation before the first has ended, and would
be one more secret that can forge. The cost is not the reason: a second signature takes 2.7 µs more
and 48 bytes (ADR 0074), opening the previous secret 3 µs, beside a request that takes
milliseconds.

**No limit on how often.** One planned rotation at a time is a rule about its life, not its
frequency: once it is completed the next can begin. A rotation overwrites the row's columns, so its only
growth is one audit entry, 224 bytes, as for any change of a destination.

| Use | Entries a year | Size |
|---|---|---|
| 100 destinations, each rotated every quarter | 400 | 90 KB |
| An admin's script at the organization's whole request limit (600 a minute), all year | 315 million | 71 GB before indexes |

The second row holds for every audited change, and a limit here would leave it open
through the others. What bounds it is the audit log's retention, which is not built
(ARCHITECTURE.md, _Known limits_). Until then a script is held by the request limit and by
the password it must type again every 5 minutes. A rotation takes 6 ms, on one row.

**The sweep erases at most 1000 previous secrets of an organization a run**, its batch for
deliveries (ADR 0062). It runs every minute, and an organization's request limit allows 600
rotations a minute, so it cannot fall behind. 1000 take 20 ms. With none ended, the question
costs 1.2 ms a run over 1,500 destinations: no index is needed.

## Not done here

| Deferred | Reason | When to revisit |
|---|---|---|
| Pausing a destination and holding its deliveries until it is resumed | A forgotten resume silences it; the retry window and a retry by hand cover the switch, but for a `superseded` opening (above) | Deliveries refused in an immediate rotation keep ending `failed` at the window's end |
| Counting a refused alert's window from the rotation when that is later, or any other retry of a rotation's own | How long a refused alert is retried is a question about every delivery (ADR 0054), and open | That question is settled, for every refusal |
| Taking back a planned rotation whose answer was lost, so the old secret stays and another can begin | An immediate rotation gives a new secret at once, at the cost of the alerts refused until it is installed | Immediate rotations soon after a planned one in the audit log |
| Flagging secrets older than a set age | Nobody asked; rotation is never forced | A client's security policy requires secrets to expire |
| A rate limit on rotations | It would not bound the audit log, its only growth (above) | Rotations of one destination many times an hour in the audit log |
| An overlap the caller chooses, or a longer one | No evidence yet that a day is too short | The query above finds refused alerts for more than one customer |

## Known limits

- An attempt in flight during an immediate rotation can arrive signed with the old secret,
  within its hard limit (15 s by default, 65 s at the longest timeout, 135 s in the
  exception ADR 0054 names). If its worker dies before
  recording it, no line is logged.
- After a rollback to a release without rotation, requests are signed with the current
  secret only: a receiver still on the old one refuses until it switches. That release
  re-encrypts no previous secret, and the overlap's end erases it after the next upgrade.
- An alert whose window ended while it waited has one attempt after an immediate rotation
  (the table above).
- The new secret of a planned rotation is in one answer. If that is lost, another planned
  rotation is refused for the rest of the day, after which Pulse signs only with a secret
  nobody has: rotate with `immediate` before that and install what it answers.
- The sweep runs in active organizations: a deleted organization's previous secret stays
  sealed on its row until the organization is restored or purged. It signs nothing.
- A dump taken during a planned rotation that was completed since brings its old secret back,
  to sign until its first end, at most 24 hours after that rotation.
- Dumps taken before a rotation hold the old secret, sealed, until they are deleted.
  Restoring one signs with it again, and brings back a URL changed and a destination
  switched off or deleted since: docs/RESTORE.md (A7, B7) has each done again. The calls
  and the log filter there were tried on a running Pulse; a restore with them was not
  rehearsed.
