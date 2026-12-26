# 68. Replacing a webhook's secret, planned or immediate

- Status: accepted, built. That rotation happens only when the customer asks, never
  forced and never started by Pulse, was decided on 2026-11-22; planned and immediate
  rotation, without a pause, with the phase 2 plan on 2026-12-10. The engineering
  choices below are this ADR's.
- Builds on: [ADR 0046](0046-destinations.md) (sealed credentials, the operator's key),
  [ADR 0054](0054-delivery-per-destination.md) (the signature's list, the retry window),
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
    two --> two: planned (the older one is destroyed)
    two --> one: immediate, or 24 hours later
    one --> one: immediate
```

### A planned rotation

| Option | Gives | Costs |
|---|---|---|
| **24 hours of two signatures, fixed (chosen)** | No alert is refused while the receiver switches; nothing to choose or validate | A receiver not switched in a day refuses from then on |
| An overlap the caller chooses | Fits any receiver | One more value to validate and explain, and long overlaps left open |
| No overlap | One secret at any time | Alerts refused between the two switches |

- **At most one previous secret.** Rotating again in an overlap destroys the older one.
- **Its end is compared at each attempt**, with the attempt's own time on the database's
  clock. The next sweep erases it, but signing never waits for that.
- **The previous secret has its own columns**, `previous_secret_ciphertext`,
  `previous_key_id` and `previous_secret_valid_until`, all or none
  (`ck_destination_previous_secret`). Inside the sealed credentials it would need no
  migration, but the sweep would have to open and seal every row to find the ended ones.
- **A previous secret that no key opens is logged and left out** of the signature. The
  receiver may have switched already; ending the delivery `cannot_decrypt` would lose it.

### An immediate rotation, after a leak

| Option | Gives | Costs |
|---|---|---|
| **The old secret destroyed at once, sending goes on (chosen)** | The leak is closed at once; refused alerts are retried for `PULSE_DELIVERY_RETRY_MINUTES`, then `failed` and sent again by hand | An alert waits, or fails, until the receiver has the new secret |
| The same, with deliveries held until someone resumes | Nothing is refused meanwhile | A forgotten resume silences the destination; deferred |
| Delete and make another, as before | Nothing to build | Loses the history |

- **Pulse stops signing; it cannot make the receiver refuse.** Whoever runs the receiver
  removes the old secret there.
- **An attempt already claimed can still go out signed with the old secret.** It cannot be
  called back. When it is recorded, and for a test too, the secret it was signed with is
  compared with those the row holds, and `signed_with_destroyed_secret` is logged.
- **Someone who cannot wait for the receiver** sets the destination `inactive`: what is
  pending is skipped, and no attempt starts after that commits (ADR 0046).
- **A Slack or webhook URL is rotated by changing it** (`PATCH` with `url`): the URL is
  the credential, and a change is already immediate.

### Two changes at once

A rotation locks the destination's row (`FOR NO KEY UPDATE`) and opens the credentials
under that lock, so two rotations run one after the other and each keeps the newest URL.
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

- *Lower bound, from the code.* A delivery being retried when the rotation commits must be
  able to end while the old secret still signs. Its retries last at most
  `PULSE_DELIVERY_RETRY_MINUTES` (30 minutes; 360 at most) and one `Retry-After` past
  that (60 minutes at most): 1.5 hours by default, 7 hours at the longest setting. A test
  fails if those bounds ever grow past the overlap.
- *Older deliveries need no longer one.* One that waits up to
  `PULSE_DELIVERY_MAX_AGE_HOURS` (48) for a broker or an hourly slot, or that is sent again
  by hand, is signed at each attempt with the secrets of that moment: always with the
  current one. No request made earlier is stored and sent later.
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
serve only someone who rotates twice in a day before installing the first, and would be one
more secret that can forge. The cost is not the reason: a second signature takes 2 µs more
(2.9 to 5.0), opening the previous secret 3 µs, and the header grows from 67 to 135 bytes,
beside a request that takes milliseconds.

**No limit of its own on rotations.** A rotation overwrites the row's columns, so its only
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
| Pausing a destination and holding its deliveries until it is resumed | A forgotten resume silences it; the retry window and a retry by hand cover the switch | Deliveries refused in an immediate rotation keep ending `failed` at the window's end |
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
- The sweep runs in active organizations: a deleted organization's previous secret stays
  sealed on its row until the organization is restored or purged. It signs nothing.
- Dumps taken before a rotation hold the old secret, sealed, until they are deleted.
  Restoring one signs with it again, and brings back a URL changed and a destination
  switched off or deleted since: docs/RESTORE.md (A7, B7) has each done again.
