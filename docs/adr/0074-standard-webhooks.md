# 74. Webhooks signed as Standard Webhooks says

- Status: accepted 2026-12-28, built. Two choices were the owner's: the standard rather
  than a scheme of Pulse's own (options B and C below), and v0.3.0 without a notice period.
- Builds on: [ADR 0054](0054-delivery-per-destination.md) (the attempt's time, the window,
  the body's version and ids, which stay as they are), [ADR 0046](0046-destinations.md)
  (a secret per destination, sealed), [ADR 0041](0041-releases-that-stay-compatible.md)
  (notice before a breaking change), [ADR 0006](0006-alert-delivery.md) (the first signature).

## Context

v0.2.0 signs a webhook's body alone, so a request someone captured verifies for ever: a
"resolved" of last week, sent again during an outage, is believed. The signature has to
cover the time, and it is better that it covers the id by which receivers drop repeats.

Whoever writes a receiver has to write that check. It is short and easy to get wrong:
comparing in constant time, reading the raw bytes, checking the clock in both directions,
accepting two signatures while a secret is replaced.

Pulse's secrets already begin with `whsec_`, the prefix of
[Standard Webhooks](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md),
an open specification with reference libraries in nine languages.
[OpenAI](https://platform.openai.com/docs/guides/webhooks),
[Supabase](https://supabase.com/docs/guides/auth/auth-hooks),
[Zapier](https://docs.zapier.com/white-label/connection-webhooks/verify-signatures) and
[incident.io](https://docs.incident.io/integrations/webhooks) sign this way. But Pulse's secrets were written in
another base64, so a receiver who recognised the prefix and took the library failed.

## Decision

A webhook request carries the standard's three headers and nothing of its own
(`notifications/signing.py`):

| Header | Value |
|---|---|
| `webhook-id` | the delivery's id, the same on every attempt |
| `webhook-timestamp` | the attempt's time, unix seconds |
| `webhook-signature` | `v1,<base64>`, one per secret, separated by spaces |

Each signature is the HMAC-SHA256 of `<id>.<timestamp>.<body>`. Its key is the 32 bytes the
secret's text stands for, not the text. The id is a UUID and the time an integer, so
neither holds the dot that separates them, as the specification asks.

### Which format

| Option | Gives | Costs |
|---|---|---|
| A. The body alone, as v0.2.0 | Nothing to change | A captured request works for ever |
| B. A scheme of our own over the time and the body, as [Stripe](https://docs.stripe.com/webhooks) and [Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack) have | The same protection against a replay | Every receiver writes its own check, in its own language: Stripe and Slack ship libraries, Pulse would not; `whsec_` goes on misleading |
| **C. Standard Webhooks, `v1` (chosen)** | Ready-made libraries; the id is signed; new header names; the list for rotation is part of it | The key is decoded from the secret, one step more for whoever writes the check by hand |
| D. Standard Webhooks, `v2a` (Ed25519) | A receiver's leak forges nothing | A private key to keep and rotate, and public keys to publish; Pulse has neither. The specification prefers it when sender and receiver do not trust each other's keeping; here a leaked secret forges alerts to its own destination only |

`v2a` can be added later beside `v1` in the same header, without breaking a receiver.

### The secrets that exist

A new secret is 32 random bytes in standard base64 with its padding, 44 characters after
`whsec_`. Installations built from `main` hold secrets in URL-safe base64 without padding.
No release ever made one. Read by the reference libraries 1.4.2, 20,000 secrets each:

| Library | Read as another key, or refused |
|---|---|
| Python | 74%: it skips `-` and `_`, which gives another key without a word (50%) or a length that is no base64, an error (24%) |
| JavaScript | all, with an error: the padding is missing |

| Option | Gives | Costs |
|---|---|---|
| **Pulse signs with the same 32 bytes, however the text is written (chosen)** | No migration, and a rollback finds every secret as it was | The receiver adds a copy in standard base64 for the new check: after `whsec_`, `-` to `+`, `_` to `/`, and `=` at the end. It keeps the first spelling for the old check, whose key is the text (the upgrade notes) |
| Rewrite the sealed secrets in a migration | One spelling in the database | Changes nothing for the receiver, who holds the old text; opens every secret in a migration |
| Refuse them until a new destination is made | One spelling everywhere | Alerts stop |

### Without a notice period

ADR 0041 asked for 90 days and one release before a webhook changes in a way that breaks
receivers, whatever the version.

| Option | Gives | Costs |
|---|---|---|
| **Replace the old signature in v0.3.0 (chosen)** | One format; every v0.3.0 webhook can be protected from replays | An exception to a written promise |
| Both for 90 days | The promise kept | Protects nobody: v0.3.0 replaces `PULSE_WEBHOOK_SECRET` with a secret per destination, so a receiver of v0.2.0 refuses the old signature too until someone gives it the new secret |
| The body alone in v0.3.0, this in v0.4.0 | No change now | v0.3.0's webhooks can be replayed, and its receivers change twice |

For webhooks the notice is a promise from 1.0.0 on (ADR 0041). Before that, a change that
breaks receivers is marked and the upgrade notes say what to do. This format allows a
notice: its headers can be sent beside others.

### The body

It stays ADR 0054's: flat, with `version`, `event` and `occurred_at`. The specification
recommends `type`, `timestamp` and `data` and calls it optional; no library reads them.
Taking them would rename fields that v0.2.0's receivers read, and protect nothing.

## How it is checked

- `tests/notifications/test_webhook.py` checks what Pulse sends with the reference library
  for Python (`standardwebhooks`, a development dependency), and runs both Python receivers
  of the README as they are printed.
- `tests/notifications/standard_webhooks/vectors.json` holds signed requests, made with the
  library and not with Pulse, and what a receiver must answer: as sent, 300 and 301 s
  later, an hour later under a new time, a changed body, another id, another secret, two
  signatures read with either secret, and a URL-safe secret rewritten. CI checks that Pulse
  makes the same headers and that the Python library gives those answers.
- Requests of a running Pulse (a test of a destination, an incident's opening and its end)
  were given to the Python, JavaScript and Go libraries, 1.4.2 each, by hand on 2026-12-28:
  21 cases, 0 wrong in any. Refused: another secret, a changed body, another id, a new time
  on an old signature, a request signed 310 s before, and an old secret once only the new
  one signs. Accepted: as sent, and two signatures read with either secret.
- The JavaScript library is run by hand, since CI installs no Node packages. Last run
  2026-12-28, `standardwebhooks` 1.4.2 on Node 22.23.4: `10 vectors, 0 wrong`. As long as CI
  finds that Pulse makes the vectors' headers, the result holds. To run it again, from the
  repository's top:

  ```bash
  checkout=$PWD
  cd "$(mktemp -d)"
  npm install standardwebhooks@1.4.2
  node "$checkout/tests/notifications/standard_webhooks/check.mjs"
  cd "$checkout"
  ```

## Consequences

- A receiver of v0.2.0 changes its check and its secret before or at the upgrade
  (`docs/upgrade/from-v0.2.0.md`, whose receiver for both releases a test runs as printed).
- A receiver that accepts the old and the new format during the upgrade does not open the
  new one to replays: the two are keyed differently, so a captured new request cannot be
  rewritten as an old one, even with the same secret.
- Replacing a secret without refusing an alert needs only a second secret in the call:
  `signed_headers` takes several.
- A signature costs 2.6 µs for a 1 KB body, two 5.3 µs, and the header grows from 47 to 95
  bytes (measured 2026-12-27, Python 3.14), beside a request that takes milliseconds.

## Known limits

- The libraries do not drop repeats, and Pulse cannot tell whether a receiver does.
- Their window is 5 minutes, which the Python and JavaScript ones do not let a receiver
  change. ADR 0054 says why a genuine
  request fits in it.
- Only the signature follows the standard. Its advice on delivery differs from Pulse's:
  it suggests retries over days (Pulse: `PULSE_DELIVERY_RETRY_MINUTES`, 30), a timeout of 15
  to 30 s (`PULSE_DELIVERY_TIMEOUT_S`, 5) and switching off an endpoint that answers 410
  (Pulse ends that delivery only).
- Anyone holding a destination's secret can sign for it: the receiver, and whoever it leaks to.

## When to revisit

- A receiver may not hold a secret that can sign (a customer's rule, or one endpoint shared
  by several parties): `v2a` beside `v1`.
- The specification replaces `v1`, or a reference library stops accepting it: the vectors
  fail when the development dependency is updated.
- No destination holds a URL-safe secret any more: `signing_key` can stop reading them.
- A receiver asks for the standard's body: `version` 2, a breaking change as ADR 0041 has it.
