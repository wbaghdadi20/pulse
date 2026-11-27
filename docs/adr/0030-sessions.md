# 30. Sessions: 30 days fixed, access tokens of 15 minutes, refresh tokens that work once

- Status: accepted
- Date: 2026-11-27 (Rotating sessions)

## Context

`POST /login` answered one JWT valid for an hour (ADR 0013). Nothing could cancel
it, and a stolen one worked until it expired without anything noticing. With
organizations, a stolen token opens more. Pulse needs tokens that can be ended,
and a way to notice a copy being used.

## Options decided by the ticket

| What | Gives | Costs |
| --- | --- | --- |
| **A short access token, a refresh token tied to a session in Postgres** | an ended session stops every token of it; a stolen access token is worth 15 minutes | a refresh every 15 minutes; a table read on each request |
| Keep one long JWT, add a denylist | no refresh | the denylist is read on each request anyway, and the exposure stays an hour |
| Opaque access tokens, each a row looked up on each request | simplest to revoke | `via` and `auth_time` belong to each token, not each session: every access token, refreshes included, is a row to write and keep |

| Reuse of a refresh token | Gives | Costs |
| --- | --- | --- |
| **Strict: the second use revokes the session (RFC 9700)** | whichever of the thief and the owner refreshes second ends both | a client that refreshes twice at once, or loses an answer, logs itself out |
| A grace window that answers the same new tokens again | clumsy clients keep working | tokens are stored hashed and cannot be answered twice; a thief inside the window goes unnoticed |
| 409 inside a window | no logout for a double refresh | if the thief refreshes first, the theft goes unnoticed |

| How long a login lasts | Gives | Costs |
| --- | --- | --- |
| **30 days from the login, fixed** | every session ends, so a forgotten token stops on its own | a login a month |
| Sliding, extended by use | no login for an active client | a stolen session used every day never ends |

| What a token says about the password | Gives | Costs |
| --- | --- | --- |
| **`auth_time` (the login), `reauth_time` (the last confirmation, from "Password check, guessing limits, activity"), and `via` (`password` or `refresh`)** | a refresh changes neither time and says `via: refresh`, so a refreshed token can never pass as a recent password, and the login time stays visible | three claims to issue and check, `reauth_time` only on a confirmation's token |
| One `auth_time` that a refresh or a confirmation moves | one claim | a refresh would carry a fresh time: a stolen refresh token would inherit a recent password |
| `auth_time` and `reauth_time`, no `via` | two claims | a refresh must copy or drop `reauth_time`; copying it lets a stolen refresh token inherit a confirmation, and nothing in the token says it came from a refresh |

## Options decided while building it

| Claiming a refresh token | Gives | Costs |
| --- | --- | --- |
| **One `UPDATE ... FROM sessions ... RETURNING`, conditions on the token's row** | one statement; Postgres re-checks `used_at IS NULL` on the newest row after a lock wait | raw SQL |
| Django's `.filter(...).update()` | the ORM | across a join it is `WHERE id IN (SELECT ...)`, not re-checked: two refreshes at once both get tokens (tried; the race tests fail) |
| `SELECT ... FOR UPDATE`, then an `UPDATE` | the ORM | two statements, one more round trip |

| What is stored of a refresh token | Gives | Costs |
| --- | --- | --- |
| **Its sha256** (the ticket's) | a copy of the database holds nothing usable; independent of any key | rotating `PULSE_JWT_SECRET` no longer logs anyone out: `make end-sessions` does |
| An HMAC with `PULSE_JWT_SECRET` | rotating the secret ends every session, as before | the secret is needed to look a token up; rotating it can no longer be done without logging everyone out |

| `make end-sessions` | Gives | Costs |
| --- | --- | --- |
| **Revokes every open session, writes no account event** | one statement; events stay what a person did, and `GET /me/activity` later shows no logout nobody made | the person's activity does not show it; the api's log has a WARNING with the count |
| One `logout` event per person or per session | the person sees their sessions ended | a logout with no address, that they did not make, next to their real ones |

| What `request.auth` is | Gives | Costs |
| --- | --- | --- |
| **`Access`: the token's claims, and inside `/t/<slug>/` the membership** | logout reads the session id, a recent-password check reads `via` and `auth_time`, with no second decoding | `IsMember` and `current_membership` read `.membership` instead of `request.auth` |
| The membership alone, as before | no change | the claims are lost after authentication |

## Decision

- Three tables in `public`, in `accounts`: `sessions` (the `sid` claim, `expires_at`
  30 days after `created_at`, never moved, `revoked_at`), `refresh_tokens` (the
  sha256 of the token, `used_at`, `replaced_by_id`, and its own `expires_at`) and
  `account_events` (`login` and `refresh_reused` so far).
- A login writes the session, its first refresh token and the `login` event in one
  transaction, and answers an access token of `PULSE_JWT_TTL_SECONDS` (default
  900) and a refresh token, 32 random bytes, URL-safe. Only its hash is stored, so
  a copy of the database cannot log anyone in.
- The access token's claims are `sub`, `sid`, `auth_time`, `via`, `iat` and `exp`.
  `auth_time` is the last password login: the session's `created_at`. `via` is
  `password` on a login's token (later `/reauth`'s) and `refresh` on a refresh's.
  No role, no organization: both are read from the database on each request. A
  token without `sid`, as issued before this change, is refused: everyone logs in
  again once.
- **The session is checked on every request**, in the query that already loads the
  user, and inside `/t/<slug>/` the membership: the session row of `sid`, of `sub`,
  neither revoked nor past `expires_at`, all on one join. No statement is added,
  and an ended session answers 401 from its next request in every process.
- `POST /token/refresh` claims the token in one statement, `UPDATE refresh_tokens
  SET used_at = now() ... WHERE token_hash = ? AND used_at IS NULL AND expires_at >
  now()`, joined to a session neither revoked nor expired, `RETURNING` the session.
  The conditions are on the updated row, so of two refreshes at once the second
  waits for the first's row lock, finds `used_at` set on the newest row, and is a
  reuse. In a subquery, as Django's `update()` writes a filter across a join, the
  second would match the old row and get tokens too.
  `tests/accounts/test_refresh_race.py` catches that.
- Then `last_used_at`, only while the session is still open: a revocation that
  committed after the claim read the session wins, and the refresh answers 401.
  Then the next refresh token, and `replaced_by_id` on the old.
- A token already used, unexpired, of a session still open: the session is
  revoked, one `refresh_reused` event is written (two reuses at once revoke it
  once), the transaction commits, and only then the 401 is raised. A WARNING names
  the user id and session id. Anything else (unknown, expired, of an ended
  session) is a 401 that writes nothing. Every 401 has one body.
- **The session's end and each refresh token's are stored apart and both checked.**
  A refresh token ends at the earlier of 30 days after its creation and its
  session's end. With today's constants that is always the session's end; the
  token's own end matters if either constant changes.
- **A refresh never changes `auth_time` and never carries `reauth_time`**, and its
  tokens say `via: refresh`. "Password check, guessing limits, activity" counts a
  password login, or an explicit confirmation, at most 5 minutes old as recent;
  a stolen refresh token can never inherit that.
- `last_used_at` is written at login and refresh only: an ordinary request writes
  nothing. `/token/refresh` needs no access token, is outside `/t/`, and has the
  general limit per address. Login and refresh answer `Cache-Control: no-store`.

## Consequences

- Clients must refresh one at a time and keep only the newest refresh token. Two
  refreshes at once, or a lost answer retried with the old token, end the session:
  log in again. The README says so. Pulse has API clients only.
- A refresh is four statements in one transaction; a request is unchanged in its
  statement count, with one more join, on the sessions primary key.
- One session cannot be ended on its own until "Logout and session list", which
  adds logout, the list, the limit of 10 and the daily deletion of ended sessions:
  until then an operator can only end every session (`make end-sessions`), and
  sessions and their tokens stay in the tables after they end.
- A stolen refresh token works until its owner next refreshes, which ends the
  session for both, or until the session's end if the owner never does.
- Rotating `PULSE_JWT_SECRET` no longer logs everyone out: access tokens fail, but
  refresh tokens are not signed with it, so the next refresh answers tokens signed
  with the new secret. After a leak of the secret, change it first: only that stops
  access tokens forged with it, for any session whose id the holder has seen.
  Then `make end-sessions` ends every open session: a secret rarely leaks alone,
  so tokens may have been taken too. Run twice, it ends nothing more.
- `/token/refresh` is left out of `ATOMIC_REQUESTS` (`non_atomic_requests`), so a
  reuse's revocation commits even if that setting is turned on; a caller must not
  wrap `services.refresh` in a transaction of its own.
- The `refresh_reused` event has the address the reused token came from.
- Deleting a user deletes their sessions, refresh tokens and events in the
  database (`DB_CASCADE`, `ON DELETE CASCADE`), so an SQL `DELETE` does too, and
  deleting sessions is one statement that takes their refresh tokens along.
  `replaced_by_id` is `DB_SET_NULL`: Django refuses a mix of database and Python
  cascades on one model.

## When to revisit

- **A grace window for double refreshes.** Signal: `refresh_reused` events from
  one client's own retries, not thefts: a reuse within a second of the first use,
  from the same address, for more than a few clients a week; a browser client
  with several tabs is the likely cause. A window that answers 401 without
  revoking has the cost of the rejected 409: a thief who refreshes first goes
  unnoticed. Better first: a client-side lock (one refresh at a time per client),
  then, if that is not enough, a window limited to the same address.
- **Sliding sessions.** Signal: users complaining about the monthly login, or a
  browser client with long-lived tabs. A sliding end would need a hard cap too, so
  that a stolen session used every day still ends.
- **The access token's 15 minutes.** Signal: `POST /token/refresh` above 5% of API
  requests in the request log, or a client that cannot refresh in the background.
  Longer means a stolen token is worth more.
- **No account event for `make end-sessions`.** Signal: a person asking why all
  their sessions ended, once `GET /me/activity` ("Password check, guessing limits,
  activity") shows their logouts. Then an event of its own (`ended_by_operator`)
  rather than a `logout` they did not make.
- **Signing refresh tokens with the secret.** Signal: an operator who rotates
  `PULSE_JWT_SECRET` and expects everyone logged out. `make end-sessions` covers it
  today; an HMAC would tie the two together at the cost of a key needed to look a
  token up.
- **The session check on every request.** Signal: the session join showing in the
  request's query plan as more than an index lookup on `sessions_pkey`, or a
  replica lag that lets an ended session through. A cache would then need
  invalidating on every revocation.
