# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**

### Configuration

- **Only if the user in `PULSE_REDIS_URL` is limited to key patterns**: let it write `redis_guard:trial`
  (`~redis_guard:trial`) before the upgrade. Refused, a process that met one failure of Redis goes on treating it as
  down, and answers logins with 503 ([CONFIGURATION.md](../CONFIGURATION.md)). The Redis that Pulse ships has no such user.

### Application and API

The API is backward-compatible with v0.3.0.

- **While Redis is down, Pulse answers instead of failing** ([README → While Redis is
  down](../../README.md#while-redis-is-down)). In v0.3.0 nearly every request answered 500, after up to 5 seconds. Now
  the status page and every other read answer, and `POST /login`, `/signup` and `/reauth` answer 503 with
  `Retry-After: 5`. A client that treats 500 on these three as "try again later" must do the same for 503.

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
