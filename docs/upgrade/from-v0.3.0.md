# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Webhook receivers must accept a new signature before the upgrade, or they refuse every alert after it. No planned
stop: migrate first, then the new code ([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**

### Application and API

- **A webhook's signature now covers the time it was sent** ([ADR 0054](../adr/0054-delivery-per-destination.md)).
  v0.3.0 sent `X-Pulse-Signature: <hex>`, the HMAC-SHA256 of the body. Now it is `X-Pulse-Signature: v1=<hex>`, over the
  new header `X-Pulse-Timestamp`, a dot and the body, with the same secret. A receiver that still checks the old format
  refuses every alert; Pulse retries each for `PULSE_DELIVERY_RETRY_MINUTES` (30 by default), then it is `failed`, and an
  owner or admin can send it again ([README → The delivery log](../../README.md#the-delivery-log)). Slack and email
  destinations do not change. To lose no alert, for each webhook:
  1. Before the upgrade, make the receiver accept both: a header that starts with `v1=` is checked as
     [README → Receiving alerts](../../README.md#receiving-alerts) says, any other as before.
     In the old format, also refuse a body that is not a JSON object: a captured new request can be rewritten to pass the
     old check, at any age, but its body is then no longer JSON. Keep one list of handled ids for both formats,
     `webhook-id` in the old and the body's `delivery_id` in the new: they are equal, so a delivery you stored from
     v0.3.0 is dropped as a repeat if Pulse sends it again after the upgrade.
  2. Upgrade, then test the destination (`POST /t/<slug>/destinations/<id>/ping/`): its `last_ping` shows a 2xx.
  3. Once no rollback to v0.3.0 is planned, stop accepting the old format: until then, a captured v0.3.0 request can
     still be replayed.
- **New fields in the webhook's body**: `version` (1), `event_id`, `occurred_at`, `delivery_id` (equal to the
  `webhook-id` header), `attempt` and `fallback`. None is removed or renamed. A receiver that refuses fields it does not
  know must accept them.

## Deprecated

None. The old signature is replaced in this release, not deprecated: sent beside the new one, it could still be
replayed.
