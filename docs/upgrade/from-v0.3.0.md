# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)). Some people log in again.**

### Application and API

- **A session ends 7 days after its last use** ([ADR 0030](../adr/0030-sessions.md)), as well as 30 days after
  its login. A use is a login, a refresh or a `POST /reauth`. From the upgrade, whoever has not used a session
  for 7 days gets a 401 and logs in again; so does a script that keeps a refresh token and runs less than once a
  week, which is better served by an [API key](../../README.md#api-keys). `refresh_expires_in` still counts
  down to the 30 days. After a rollback, v0.3.0 accepts such a session again until its 30 days end, unless it was
  revoked meanwhile.
- **10 wrong passwords in a row on `POST /reauth` end the session** they were typed in
  ([ADR 0030](../adr/0030-sessions.md)): the 10th answers 403 as before, the next request 401, and the person logs in
  again. `GET /me/activity` has a new `action`, `reauth_session_ended`: a client that rejects values it does not
  know must accept it.

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
