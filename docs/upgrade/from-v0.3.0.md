# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**

### Database and migration

- **One migration, `notifications` 0010, adds three columns and a rule to `destinations`.** It rewrites no row,
  and v0.3.0 works with it: a rollback needs no step in the database.
- **After a rollback, v0.3.0 signs with a webhook's current secret only.** If a planned replacement was under way, a
  receiver that still has the old secret refuses every alert until it has the new one: install it before
  the rollback. v0.3.0 cannot replace a secret; what was replaced stays replaced. The old secret stays in its row,
  sealed, signs nothing, and is erased within minutes of the next upgrade once its 24 hours are over.

### Application and API

The API is backward-compatible with v0.3.0.

- **A webhook's secret can be replaced, and `webhook-signature` then holds two signatures for 24 hours**, separated by a
  space, as [Standard Webhooks](https://www.standardwebhooks.com/) says. It happens only after someone asks for a
  planned replacement. A receiver that uses one of its libraries, or a check from the README, needs no change. One
  with a check of its own that compares the whole header with one value refuses such a request: make it accept any
  value of the list before the first planned replacement
  ([README → Receiving alerts](../../README.md#receiving-alerts)).

### Deployment

- **`make check-secrets` and `make reencrypt-secrets` name the column** of a secret that no key opens:
  `failing notifications.Destination <id> (<column>)`. A script that reads these lines has to expect it.

## Highlights

- An owner or admin replaces a webhook's signing secret without deleting the destination: planned, with both secrets
  signing for 24 hours and one at a time, or immediate, after a leak. Once the receiver has switched, the old secret can be ended early
  ([README → Alert destinations](../../README.md#alert-destinations)).

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
