# 30. Sessions: 30 days fixed, access tokens of 15 minutes, refresh tokens that work once

- Status: accepted, amended 2026-11-27 (Logout and session list), 2026-11-27
  (Password check, guessing limits, activity), 2026-12-01 (Review follow-ups),
  2026-12-15 (A recent code), 2026-12-26 (Unused sessions) and 2026-12-26 (Wrong
  passwords in a row)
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
  sha256 of the token, `used_at`, and its own `expires_at`; `replaced_by_id` until
  the amendment "Review follow-ups") and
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
  Then the next refresh token, whose `created_at` is the old one's `used_at`.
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
- `last_used_at` is written at login and refresh only (and at `/reauth`, since
  "Password check, guessing limits, activity"): an ordinary request writes
  nothing. `/token/refresh` needs no access token, is outside `/t/`, and has the
  general limit per address. Login and refresh answer `Cache-Control: no-store`.

## Consequences

- Clients must refresh one at a time and keep only the newest refresh token. Two
  refreshes at once, or a lost answer retried with the old token, end the session:
  log in again. The README says so. Pulse has API clients only.
- A refresh is three statements in one transaction (four until "Review
  follow-ups"); a request is unchanged in its
  statement count, with one more join, on the sessions primary key.
- One session cannot be ended on its own until "Logout and session list", which
  adds logout, the list, the limit of 10 and the daily deletion of ended sessions:
  until then an operator can only end every session (`make end-sessions`), and
  sessions and their tokens stay in the tables after they end. (Done: see the
  amendment below.)
- A stolen refresh token works until its owner next refreshes, which ends the
  session for both, or until the session's end if the owner never does. (Since
  the amendment below, also until the owner ends that session; since "Unused
  sessions", the end comes 7 days after the session's last use.)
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

## Amended 2026-11-27 (Logout and session list)

A person can now end their own sessions, and ended sessions no longer pile up.
(The used refresh tokens of an open session still do, until the session is
deleted: see "Review follow-ups".)

- `POST /logout` ends the access token's session; `POST /logout/all` every session
  of the caller, this one included; `DELETE /me/sessions/<id>` one of them, the
  current one allowed. Each writes one `logout` event. `GET /me/sessions` lists
  the open ones, most recently used first, with `current` marking this token's.
  An id that is unknown, ended or someone else's is one 404. The session check of
  every request makes each ending take effect from the next request, in every
  process.
- **At most 10 open sessions a person.** A login that would make 11 ends the one
  with the oldest `last_used_at`, in the login's transaction, rather than refusing
  the login: someone locked out by forgotten sessions could not fix it. The ended
  one is logged at INFO with the user id and session id, and writes no account
  event, like `make end-sessions`: the person did not end it. Its refresh token
  then answers 401 and is not a reuse, since its session has ended. (Since
  "Review follow-ups", a session used within one access token's lifetime is
  spared, up to 20 open sessions.)
- **Daily deletion.** `accounts.tasks.delete_ended_sessions`, at 03:00 UTC, deletes
  the sessions revoked or expired more than 30 days ago, in one `DELETE`; their
  refresh tokens go with them (`ON DELETE CASCADE`). Account events stay (until
  "Review follow-ups": 90 days). Run
  twice, it deletes nothing more. A reuse of a deleted session's refresh token is
  an unknown token: 401, nothing recorded, and its session had ended long before.

| What the 11th login does | Gives | Costs |
| --- | --- | --- |
| **Ends the open session with the oldest `last_used_at`** (the ticket's) | a person is never locked out by forgotten sessions; the session ended is the one least likely to be in use | a device unused for a while is logged out without warning |
| Ends the oldest by `created_at` | simpler to explain | ends a session used a minute ago if it was opened first |
| Refuses the login | nothing is ended behind the person's back | someone with 10 forgotten sessions cannot log in to end them |
| No limit | nothing to build | a script that logs in on every run piles up sessions for 30 days each |

| Deleting ended sessions | Gives | Costs |
| --- | --- | --- |
| **A daily beat task, one `DELETE` of sessions ended more than 30 days ago** | one statement, at a quiet hour; runs twice harmlessly | the table holds a month of ended sessions; the `DELETE` scans `sessions` |
| Delete at logout or at login | no job | an ended session and its tokens vanish at once, so nothing is left to look at when a theft is found later; an expired session nobody ends would stay forever |
| Monthly partitions, dropped whole | no scan, no dead rows | partition management for a table of a few rows per person |

30 days: as long as a session can live, so an ended session is kept at least as
long as it could have lasted, and short enough that the table stays a few rows
per person.

| Keeping concurrent logins under the limit | Gives | Costs |
| --- | --- | --- |
| **Lock the person's row, `SELECT ... FOR NO KEY UPDATE`, first in the login's transaction** | logins of one person take turns, so each counts what the one before committed: 12 at once leave 10 (with none in use: see "Review follow-ups") | one more statement per login, and a person's logins wait for each other; only after the password is checked, so nobody without it can make anyone wait |
| `FOR UPDATE` | the same | it also blocks every insert that references the person (an event, a membership) while a login runs |
| Count, insert, then check and undo | no lock | two logins can both see 9 and both insert |
| A trigger or constraint in Postgres | holds for any writer | a rule across rows is not a constraint; a trigger needs the same lock |

Logouts and ending a session do not take the lock: they only end sessions, which
cannot break the limit. An eviction ends only sessions still open, so one a logout
ended meanwhile keeps its own `revoked_at`.

Known until "Password check, guessing limits, activity":

- A stolen access token can log its owner out everywhere. It could already end
  every session one by one.
- A thief who keeps a stolen session alive can list the owner's sessions and end
  each new one as it appears, so the owner ending the thief's session one by one
  may lose that race. The escape is to log in and call `POST /logout/all` with
  that login's token at once: it ends the thief's session too, and without the
  password the thief cannot come back. That ticket closes the gap: ending a
  session other than one's own will need a password typed in the last 5 minutes,
  which a token from a refresh never carries, so a stolen session cannot end its
  owner's new login while the new login can end it. (Closed, except within a
  password login's 5 minutes: see the amendment below.)

When to revisit:

- **The limit of 10.** Signal: people reporting sessions ended that they still
  used. To check one, join the INFO line's `session_id` (`session ended by the
  limit of 10`) to `sessions.last_used_at`: a session used in the last day ended
  by the limit means the limit is too low for that person's devices.
- **Keeping ended sessions 30 days.** Signal: someone needing to see older ones,
  which account events already cover.
- **The daily `DELETE`.** Signal: the task's run taking more than 10 seconds (the
  time between beat's 03:00 and the worker's `deleted N ended sessions` line), or
  `sessions` above a few million rows. Then an index on the ends, or partitions.
- **The person's row lock.** Signal: logins of one person waiting on it for more
  than a few milliseconds (`pg_stat_activity` showing `Lock` waits on `users`
  during logins).

## Amended 2026-11-27 (Password check, guessing limits, activity)

A sensitive action now needs the password typed in the last 5 minutes.

- **Read from the access token**, like GitHub's "sudo mode": a password login or
  an explicit confirmation covers 5 minutes of work, instead of the password sent
  with each sensitive request. The token is signed, so the check needs no query.
- **Two times, kept apart.** `auth_time` is the last login with the password (the
  session's `created_at`); `reauth_time` is the last confirmation, a claim only
  `POST /reauth` writes. A token is a recent password when its `via` is
  `password` and the later of the two is at most 5 minutes old (in whole seconds,
  as the claims are). A login's token counts for 5 minutes without any `/reauth`.
- **What a refresh never carries.** A refresh changes neither time and writes no
  `reauth_time`, and its tokens say `via: refresh`, so they never count, however
  soon after the login or the confirmation. A stolen refresh token can never
  inherit a recent password. `verify` refuses a token with `reauth_time` and
  `via: refresh`, or a `reauth_time` before `auth_time` or after `iat`: Pulse never
  issues one.
- **`POST /reauth`** checks the caller's password with `check_password` and answers
  a new access token of the same session: the login's `auth_time`, `reauth_time`
  now, `via: password`. It writes a `reauth` event and moves `last_used_at`, only
  while the session is still open (otherwise 401: an ending that committed
  meanwhile wins). The refresh token does not change. A wrong password is 403
  `invalid_password` and a `reauth_failed` event with the address, so the owner
  sees someone holding one of their sessions guessing; it counts against that
  session's limit of wrong passwords (ADR 0016). `/login` and `/reauth` are left
  out of `ATOMIC_REQUESTS`, as `/token/refresh`, so a failure's event commits
  although the answer is an error.
- **One shared check**, in `accounts/permissions.py`, with one answer: 403
  `{"detail": "Confirm your password.", "code": "reauth_required"}`.
  - A view whose need is known from the request alone sets
    `permission_classes = sensitive(*role_checks)`: the defaults
    (`IsAuthenticated`, `IsMember`), its role checks, then `RecentPassword`. So a
    missing token is a 401, a non-member a 404, a role that may not act gets that
    role's 403, and only then the password is asked for. Without a token
    `RecentPassword` answers 401 itself, wherever it is listed, and a test walks
    every route to check each view that uses it lists it last after the defaults.
  - A view whose need depends on the request, as ending another session, returns
    `sensitive()`'s classes from `get_permissions` when it applies.
  - A need that is known only after a lookup (removing an admin rather than a
    member, say) is checked in the service, after the lookup and before any
    change: `services.require_recent_password(claims)`, with the claims the view
    passes from `current_access(request)`. The permission calls the same
    function; there is no other check.
- Applied here to `POST /logout/all`, and to `DELETE /me/sessions/<id>` when the id
  is not the token's own session, checked before the lookup: without a recent
  password any other id is the 403, real or not, and with one the 404 of an
  unknown, ended or someone else's id is unchanged. Other methods on that URL
  answer 405 as before. Ending one's own session and `POST /logout` need only the
  token.
- **Activity.** `GET /me/activity` lists the caller's account events, newest first,
  with limit and offset. `/login` writes `login_failed` for a wrong password on an
  existing account, nothing for an unknown email. Any valid token of the person
  can read it, a refreshed one included: someone holding a stolen session sees
  the addresses of the owner's logins. Events are never deleted yet (90 days since
  "Review follow-ups"), and
  `login_failed` is the one an anonymous caller can cause, up to 10 a minute per
  email; `request_id` is whatever `X-Request-ID` the client sent, if it sent one.

| How a sensitive action proves the password | Gives | Costs |
| --- | --- | --- |
| **Read from the access token: `via`, `auth_time`, `reauth_time` (the ticket's)** | no query; a login or one confirmation covers 5 minutes of work; a refreshed token can never carry it | a token from a password login can do any sensitive action for the rest of its 5 minutes |
| The password in the body of each sensitive request | each action confirmed on its own | every client form asks again; the password travels on more requests, and each check costs an argon2 hash |
| A "confirmed until" time on the session row, set by `/reauth` | revocable before the 5 minutes end | a column and a write; every token of the session, a refreshed one included, would inherit it |

**`reauth_failed`, a deviation from the ticket.** The ticket's actions are `login`,
`login_failed`, `logout`, `refresh_reused` and `reauth`; a wrong `/reauth`
password writes `reauth_failed` too. Without it the owner's activity never shows
someone inside one of their sessions guessing their password, which is the case
`GET /me/activity` exists for: only a session's holder can reach `/reauth`, so it
is a stronger sign of theft than `login_failed`, which anyone can cause. Cost: a
migration (`accounts/0003`) that adds a choice and changes no column, one more
`action` value for clients, and up to 10 rows a minute per held session in a
table that is not pruned yet (since "Review follow-ups", for 90 days). To follow the ticket instead: remove the
`record_event` call for it in `services.reauth`; the choice and any rows can stay.

| Where the recent-password check lives | Gives | Costs |
| --- | --- | --- |
| **A DRF permission, raising a domain error that the central handler turns into the 403** | declared on the view like any other permission; one place for the rule (`services.password_is_recent`) and the answer | a view whose need depends on the request (ending another session) picks its permissions in `get_permissions` |
| A check called inside each view or service | any condition | each ticket would write its own call, and could forget it or place it after a lookup |
| A second permission for "another session" | no `get_permissions` | two checks to keep alike, and a later ticket could copy the wrong one |

| Ending another session | Gives | Costs |
| --- | --- | --- |
| **Needs a recent password; one's own does not** | a thief with a refreshed token can no longer end the owner's new login, while the owner's fresh login ends the thief's | after 5 minutes the owner confirms the password to end a lost device's session |
| Only the token, as before | no confirmation | the race the amendment above documented |

Both gaps the amendment above left are closed: a stolen access token can no
longer log its owner out everywhere unless it is from a password login less than
5 minutes old, and a thief holding a refreshed token cannot end the owner's new
sessions, while the owner's new login, or a confirmation on any session of the
owner's, can end the thief's. Wrong passwords elsewhere cannot stop that
confirmation: `/reauth` counts them per session (ADR 0016), and only the limit
per address, shared with `/login`, applies across sessions. What remains: a token
from a password login, for the rest of its 5 minutes, can do any sensitive action;
that is the window of the check itself. Someone failing at `/login` on the email
can keep a fresh login waiting, minute by minute, so an owner with no open session
left may not get in while that goes on.

When to revisit:

- **The 5 minutes.** Signal: owners confirming their password several times in
  one sitting (several `reauth` events within 15 minutes of each other, often).
  Longer means a stolen password-login token can do more for longer.
- **Reading the recent password from the token.** Signal: a sensitive action that
  must be confirmed for that action alone (a payment, deleting an organization
  with its data), where a 5-minute window is too broad. Then that action takes
  the password in its own body, through the same `require_recent_password`.
- **`GET /me/activity` readable by any token.** Signal: a thief seen reading it
  (requests to `/me/activity` from a session later reported stolen). Then reading
  it needs a recent password too.
- **Account events never deleted.** Signal: `account_events` above a few million
  rows, or one person's above 100,000 (an anonymous caller can add 10
  `login_failed` a minute to a known email). (Since "Review follow-ups", deleted
  after 90 days; its own signals are there.)

## Amended 2026-12-01 (Review follow-ups)

### The limit of 10 no longer ends a session in use

`last_used_at` moves at a login, a refresh and `/reauth`, not on ordinary
requests. A session refreshed 13 minutes ago, whose access token still works for
2 minutes, was "the one unused longest" once a script had logged in 9 times
since: the 11th login ended it, and the person's next request answered 401
(`test_a_session_whose_access_token_still_works_is_not_ended`). The limit meant
to stop a script's logins piling up cut off a person mid-work.

Every access token is issued at a moment that sets `last_used_at` (a login, a
refresh, `/reauth`), so a session may hold an access token still valid exactly
when its `last_used_at` is within `PULSE_JWT_TTL_SECONDS`. A login now ends the
sessions beyond the 9 most recently used that are older than that, and, whatever
their age, those beyond the 19 most recently used: at most 20 open sessions
(`MAX_SESSIONS_WITH_THOSE_IN_USE`).

So a person has at most 10 open sessions, plus those used within the last token
lifetime, up to 20. What that allows:

- A script logging in every minute keeps about one session per minute of the
  token's lifetime in use: about 15 at the default 900 s, so the count stays near
  15 while it runs, not 10. At 3,600 s (an old `.env`) it reaches the ceiling of
  20, and from there each login ends the oldest session even if it is in use.
- A person's session left alone for longer than the token's lifetime (a lunch
  break) has no live access token, and the script's logins end it as before: its
  next refresh answers 401, and the person logs in again.

| What the limit does with sessions in use | Gives | Costs |
| --- | --- | --- |
| **Spares them up to 20 open sessions, then ends the oldest anyway** | no session with a live access token is ended until a person has 20 open; the table stays bounded whatever `PULSE_JWT_TTL_SECONDS` is | a person can hold up to 20 sessions; past 20 within one token lifetime (several scripts, or a long token lifetime), a session in use is ended again |
| Spares them with no ceiling | never ends a session in use | the count follows the login rate times the token's lifetime: about 1,440 for a script logging in every minute with a token of a day (86,400 s, the highest allowed), per address |
| Refuse the 11th login while every candidate is in use | the limit stays exact | a script storm also blocks the person's login on a new device |
| No limit until scripts have a credential of their own | nothing ended behind anyone's back | a script logging in every minute holds about 43,200 sessions in 30 days |
| Write `last_used_at` on every request | an exact "unused longest", and a session idle for a lunch break is still known to be in use | a write on every request, which this ADR avoids |

When to revisit: the INFO line `session ended by the limit of 10` for a session
whose `last_used_at` is within the last hour, more than a few times a week
(people working while scripts log in), or people at the ceiling of 20 open
sessions (`SELECT user_id, count(*) FROM sessions WHERE revoked_at IS NULL AND
expires_at > now() GROUP BY 1 HAVING count(*) >= 20`): then a credential for
scripts, rather than a different limit.

The sessions a login ended are read back as those of the list now carrying
`revoked_at = now`, not with `UPDATE ... RETURNING`. That needs raw SQL repeating
the open-session rule and the order `_open_sessions_of` keeps in one place, to
save one query on a login that ends sessions; the read-back can be wrong only if
a logout of the same session picked the same microsecond, and then only the INFO
line is.

### `replaced_by_id` dropped

The ticket's `replaced_by_id` was written on every refresh and read nowhere. The
chain it recorded is already in the rows: a refresh sets the old token's
`used_at` and the new token's `created_at` from one `now`, in one transaction,
so the chain is a join of a session's tokens on `used_at = created_at`, whatever
the clocks of several API hosts. Writing it cost a fourth statement per
refresh, an update of an indexed column (so not a HOT update: a new entry in
each of the table's indexes), 37 of the 332.8 bytes a row (8.5 for the column,
28.4 for its index, the table's fourth; measured on 2,880 rows after `VACUUM
FULL`, 295.8 after the drop), and the `DB_SET_NULL` exception to the table's
database cascades. Migration `accounts/0004` removes the column and its
index; reversing it adds the column back, empty.

| `replaced_by_id` | Gives | Costs |
| --- | --- | --- |
| **Dropped; the chain is read from `created_at` and `used_at`** | three statements a refresh, no update of an indexed column, one index fewer | a reader joins on times instead of following a key |
| Kept, as the ticket has it | the chain as a key, if anything ever reads it | the costs above, for a column nothing reads |
| Kept, without its index | no index to maintain | still a second update of each row per refresh, and a `SET NULL` that scans the table when a token is deleted |

When to revisit: a question about a theft that the order of a session's tokens
cannot answer, such as which of two tokens issued in the same microsecond came
from which; Pulse cannot issue two today.

### Account events deleted after 90 days

Events were never deleted, and `login_failed` is a row any anonymous caller can
add, 10 a minute to a known email: 14,400 a day, for good. Each holds an address,
which is personal data. `accounts.tasks.delete_old_account_events`, at 03:05 UTC,
deletes every event older than 90 days in one `DELETE`; run twice, it deletes
nothing more. `GET /me/activity` then shows the last 90 days, give or take the
day until the next run.

| How long account events stay | Gives | Costs |
| --- | --- | --- |
| **90 days** | the window of GitHub's security log; long enough to look back over a theft noticed weeks later; a flooded email holds at most about 1.3 million rows | an event older than that, and its address, is gone |
| 365 days, set by `PULSE_ACCOUNT_EVENT_KEEP_DAYS` (the planning notes') | a year of history; each operator picks | four times the rows and the addresses; a setting and its startup check to keep |
| 30 days, as ended sessions | smaller still | a theft noticed after a month leaves nothing to look at |
| For ever | the whole history | rows anyone can add, and addresses kept with no end |
| At most N `login_failed` a person | bounds a flooded email | a flood hides the oldest failures, or the newest |

The `DELETE` reads the whole table: the only index is `(user_id, at desc)`.
When to revisit: the task taking more than 10 seconds (between beat's 03:05 and
the worker's `deleted N account events` line), or one person above 100,000
events (`SELECT user_id, count(*) FROM account_events GROUP BY 1 ORDER BY 2 DESC
LIMIT 5`): then an index on `at`, or fewer `login_failed` rows a person (one per
address and minute); a person or a regulator asking for a different period.

### The used refresh tokens of an open session are kept

Every refresh leaves its used token's row, and the rows go with the session, 30
days after it ends. A client in constant use refreshes once per access token,
every 15 minutes at the default `PULSE_JWT_TTL_SECONDS` of 900, and adds 96 a
day: about 2,880 rows in a 30-day session. Measured on 2,880 rows after `VACUUM
FULL`, without `replaced_by_id`: 295.8 bytes a row with its indexes, so about
0.85 MB for such a session, held at most 60 days.

The 2,880 is that workload's estimate, not a bound. The access token's lifetime
sets how long a client in constant use can go between refreshes; nothing sets a
minimum, and every refresh is a row. Nothing caps a session's rows but the rate
of its refreshes: the general limit, `PULSE_RATE_LIMIT_PER_MINUTE`, holds one
address to 60 requests a minute, about 2.6 million rows in 30 days (about 770 MB
at the measured size), and each further address adds as much.

Those rows are what reuse detection matches. Deleting a session's used tokens
older than N days, while it is open, changes what a late replay does:

- a thief replays a token used more than N days ago, after the daily run has
  deleted it: today the session ends and `refresh_reused` is written; then a
  plain 401 and nothing recorded. The thief gets nothing either way; only the
  signal is lost.
- a thief who used a stolen token first holds the live chain; the owner's
  client, back more than N days after that use, once the daily run has deleted
  it, sends its copy: today that is a reuse and the thief's session ends; then
  the owner gets a plain 401, logs in again, and **the thief's session lives
  on** until its 30 days end. That is the case reuse detection exists for (RFC
  9700 §4.14.2: the server keeps "information about the relationship" of the
  invalidated tokens).

A shorter N does not miss every theft. Whether the second presentation of a
copied token is still caught depends on the time between the two presentations
and on when the daily deletion runs: it is still a reuse, and the session ends,
if it comes before the first daily run more than N days after the first
presentation; after that run, it is a plain 401. Any N shorter than the
session's 30 days therefore loses the owners whose copy comes back after that
run, the second case above, and N of 30 days deletes nothing before the
session's own deletion. So the rows stay.

| The used tokens of an open session | Gives | Costs |
| --- | --- | --- |
| **Kept until the session is deleted** | every replay of a token of an open session ends it | about 2,880 rows, about 0.85 MB, for a session refreshed every 15 minutes, held at most 60 days; more for a client that refreshes sooner |
| Deleted once used more than N days ago | about 96 × N rows a session refreshed every 15 minutes | an owner whose copy comes back after the first daily run more than N days after a thief's use can no longer end the thief's session by refreshing |
| The tokens of an ended session deleted at the next daily run, its row kept 30 days | no token outlives its session's end by more than a day; no detection lost, an ended session has nothing to detect | the refresh times of an ended session are gone when a theft is looked into |
| One row a session: the token carries the session and a generation, checked with an HMAC | no growth at all | a token that can be checked only with a key, which the option of hashing it was chosen to avoid |

When to revisit: `pg_total_relation_size('refresh_tokens')` above 1 GB, or a
session holding more than twice what 30 days of one refresh per access token
make, 2 × 2,592,000 / `PULSE_JWT_TTL_SECONDS` (5,760 at the default 900 s): a
client refreshing far more often than it must (`SELECT session_id, count(*) FROM
refresh_tokens GROUP BY 1 ORDER BY 2 DESC LIMIT 5`). Then first delete an ended
session's tokens at the next daily run (the third row), which costs no
detection; then, for clients that are scripts, a credential of their own that
does not rotate.

### Token answers carry `Cache-Control: no-store` only

RFC 6749 §5.1 asks a token endpoint for `Pragma: no-cache` too. RFC 9111 §5.4
deprecates `Pragma`, and says its meaning in responses was never specified;
OAuth 2.1 (draft 17, §3.2.3) asks only for `Cache-Control: no-store`. Pulse is
not an OAuth server. Its token answers are answers to `POST`, which a cache may
store only with explicit freshness and a matching `Content-Location` (RFC 9110
§9.3.3), and Pulse sends neither.

| Headers on a token answer | Gives | Costs |
| --- | --- | --- |
| **`Cache-Control: no-store`** | what RFC 9111 and OAuth 2.1 ask for | a reviewer reading RFC 6749 expects `Pragma` too |
| Add `Pragma: no-cache` | the letter of RFC 6749 | a deprecated header whose meaning in a response was never defined, on three answers and in their API docs |

When to revisit: a client or a proxy in front of Pulse that is known to cache
token answers despite `no-store`.

### Considered and not done for the MVP

Raised in review and left out on purpose. Each comes back on its trigger:

- **Remembered-device credentials** that let a device which logged in before
  skip the per-email count: before public signup or outside users.
- **A login address's history as a risk signal**: only together with
  remembered devices, never as a way past the count on its own (ADR 0016,
  amendment "Review follow-ups").
- **Metrics** for refresh volume, the size of `refresh_tokens` and its indexes,
  the cleanup's lag, and the share of token rows that belong to ended sessions:
  when the token table or its cleanup nears its operating budget. The first step
  then is to delete ended sessions' token rows (the third row of the table on
  used refresh tokens above).
- **A new refresh-token format** (the last row of that table): only if open
  sessions still dominate the table's cost once those metrics exist and ended
  sessions' token rows are gone.
- **Self-service recovery** for someone who lost every device: before the API is
  reachable by outside users (signup already exists).
- **Operator-assisted recovery**, an operator command that, after checking who
  is asking, issues a one-time recovery proof or a session: before the ERP team
  depends on Pulse for on-call access.

### Not done here

- **The session on account events.** A `session_id` on `logout` (and on `login`,
  `reauth` and `refresh_reused`) would show which device an event was about. It
  is a new field in `GET /me/activity`, one `logout/all` would need one event a
  session to fill, and the id outlives its session's deletion. Signal: a client
  that shows the activity next to the session list, or a person asking which
  device a logout ended.
- **Inactivity expiry** (done: see "Unused sessions"), which RFC 9700 §4.14.2 asks for ("Refresh tokens SHOULD
  expire if the client has been inactive for some time"). Accepted for now: a
  refresh token copied from a device that is then left unused works until its
  session's 30 days end, unless its owner ends that session. Signal: a theft found
  where the copied token was used after the owner's last refresh by more than a
  week (`refresh_reused` never fires for it, so the sign is a session in
  `GET /me/sessions` the owner does not recognise), or outside users. Proposed as
  a ticket of its own, with ending a session after many wrong `/reauth`
  passwords.

### The daily deletions are one `DELETE` each

django-tenants connects receivers to every model's `pre_delete` and
`post_delete`, so `QuerySet.delete()` never takes Django's fast path. It read
every ended session into the worker, sent two signals for each, then deleted
them by id. The amendment above promised one `DELETE`, and its test counted only
`DELETE` statements. Both daily deletions now go through `core.db.delete_at_once`,
one `DELETE`, and their tests count every statement.

| Deleting many rows that no receiver needs to see | Gives | Costs |
| --- | --- | --- |
| **`QuerySet._raw_delete()`, behind `core.db.delete_at_once`** | one statement, the filter still written with the ORM, the database's cascades still run | a private Django method, in one place; the tests fail if it changes |
| `QuerySet.delete()` | public API | every row read and two signals sent for each: a worker holding every old event at once on the first run |
| `DELETE` written in SQL | no private method | the table and its columns named in strings, beside the ORM filters they repeat |

When to revisit: a receiver that must see these deletions (an audit of deleted
sessions, say), or a Django release that changes `_raw_delete`.

### The session list and the activity are not stored either

`GET /me/sessions` holds the labels of a person's devices, and `GET /me/activity`
the addresses their logins and failures came from. Both now answer
`Cache-Control: no-store`, as the token answers do. A shared cache already may
not answer a request carrying `Authorization` from what it stored (RFC 9111
§3.5), but a private one, a browser's or an HTTP library's, may still write the
answer to disk, where it outlives the logout.

| Caching of the two lists | Gives | Costs |
| --- | --- | --- |
| **`no-store`** | no cache, private or shared, keeps the devices and addresses | every read goes to Pulse; both are small and read seldom |
| `private, no-cache` | a browser may keep the answer and must ask again before using it | the answer stays on the device's disk after the logout |
| No header, as before | nothing to send | what a cache keeps is left to its defaults |
| `no-store` on every answer that needs a token | one rule, and `GET /me/organizations` covered too | a header on answers that hold no device or address (monitors, incidents, an organization's names and roles), and an exception to write the day one of them should be cached |

When to revisit: another endpoint that shows devices, addresses or other
personal data, which gets the same header, or, past two or three of them, the
rule for every answer that needs a token; a client that needs these lists
offline, such as a mobile app showing the last known sessions, which then gets
`private` with a short `max-age`.

## Amended 2026-12-15 (A recent code)

[ADR 0056](0056-mfa.md) adds a second factor. For an account with a confirmed
one, "a recent password" also needs a code typed for the same access token in the
same 5 minutes: the claim `mfa_time`, written only on a `via=password` token, by
`/reauth` with a code (equal to `reauth_time`) and by the second step of a login
(equal to `auth_time`). `tokens.verify` checks it as it checks `reauth_time`. A
refresh's token never carries it, so a refresh never counts as a recent code, as
it never counts as a recent password.

- `/reauth` takes `code` for such an account: after the password's check (a
  wrong password is still `invalid_password`, first), a missing code is 400 on
  `code` and a wrong one 403 `invalid_mfa_code`. A right code also sets the
  session's `mfa_at` (when the session last proved its second factor, on the
  database's clock), which the policy reads (ADR 0056, D2).
- The check takes the request's access (its claims and where the session stands
  with the factor, read in the query authentication already makes), so
  `RecentPassword`, `sensitive()` and the services told whether the password is
  recent apply the code rule without change.
- `sessions.mfa_at` is a nullable column: the previous release inserts sessions
  without it, which reads as not proven (ADR 0041).

When to revisit: as ADR 0056 says.

## Amended 2026-12-26 (Unused sessions)

A session now ends 7 days after its last use, as well as 30 days after its login.
A refresh token copied from a laptop that is then put away used to work for up to
30 days, and reuse detection never fired, because the owner never refreshed again.
RFC 9700 §4.14.2 asks for this ("Refresh tokens SHOULD expire if the client has
been inactive for some time"), and OWASP's session guidance asks for both an idle
and an absolute timeout.

- **Unused** means no login, refresh or `/reauth` for `SESSION_IDLE_LIFETIME`, 7
  days: `last_used_at`, which each of the three sets. An ordinary request still
  writes nothing. Whatever issues an access token sets it, and an access token
  lives at most a day (the bound of `PULSE_JWT_TTL_SECONDS`), so one in
  use is never cut short.
- **One definition.** `accounts.models.is_open` holds the three conditions (not
  revoked, before its end, used in the last 7 days). Every request, `/reauth`,
  logging out, the session list and the limit of 10 use it; the claim of a refresh
  repeats it in its SQL.
- **Ended, not revoked.** Nothing is written when a session goes unused, as when it
  passes its 30 days. Its refresh answers the 401 of every refused refresh and
  writes nothing, and a used token of it sent again is not a reuse.
- `expires_at` and `refresh_expires_in` stay the end 30 days after the login.
- **Deleted 30 days after it ended**, like every ended session, in the same one
  `DELETE`: 37 days after its last use at the latest.
- No migration. Sessions already unused for 7 days when this release starts end
  then.

| How long a session lasts unused | Gives | Costs |
| --- | --- | --- |
| **7 days** | a copied token stops within a week of the last use; a weekend, or a long one, logs nobody out; Okta's default for unused refresh tokens | someone back from a week's holiday logs in again; an on-call engineer still gets alerts, which go to destinations |
| 1 day | a copied token is worth a day | everybody logs in again every Monday |
| 14 days | two weeks' holiday logs nobody out | twice as long for a thief |
| No limit, as before | one login a month | a copied token works for up to 30 days, unseen |
| A setting for each operator | tuned per installation | a bound, a check and a value to explain, which nobody has asked for; if one does, both lifetimes become settings together |
| A limit per organization | a client sets its own | a session belongs to a person and reaches every organization they are in, so the rule would be checked on entering each one |

| What ending every session does to the unused ones | Gives | Costs |
| --- | --- | --- |
| **Revokes them too** (`POST /logout/all`, `make end-sessions`, a second factor removed or reset; a password reset already did) | what was asked for is written: nothing opens one again | the count an operator sees includes sessions the person's list no longer shows |
| Only the open ones | the count matches the list | nothing marks an unused session as ended, so a rollback to the previous release, which has no such limit, or a longer limit later, would open it again after a theft was answered with `make end-sessions` |

Known limits:

- A thief who refreshes at least once a week keeps the session until its 30 days
  end, if the owner never refreshes or ends it.
- The previous release does not know the limit: while it runs beside this one, and
  after a rollback, it accepts a session unused for more than 7 days, and a refresh
  there is a use, which this release then honours.
- A client is not told when its session will go unused: it reads `last_used_at` in
  `GET /me/sessions`, or handles the 401.

When to revisit:

- **The 7 days.** Signal: people asking to stay logged in longer on a device they
  trust; or `refresh_reused` events that show stolen tokens being used within the
  week, which asks for a shorter limit.
- **A limit per organization.** Signal: a client that asks for its own.

## Amended 2026-12-26 (Wrong passwords in a row)

The 10th wrong password in a row at `/reauth` ends the session it was typed in.
Until now a stolen session could guess its owner's password there 10 times a
minute (ADR 0016) for as long as it lived: 432,000 guesses in 30 days, from enough
addresses.

- `sessions.failed_reauths` counts the wrong passwords since the last right one
  (`MAX_WRONG_REAUTHS_IN_A_ROW`, 10). The 10th answers 403 `invalid_password` like
  the others; in the same transaction the session is revoked and
  `reauth_session_ended` written after `reauth_failed`, and one WARNING names the
  user id and session id. As for a reused refresh token, the ending commits although
  the answer is an error.
- Only the holder of a session can reach its `/reauth`, so nobody else can end it
  this way. The person's other sessions go on.
- **A right password sets the count to 0 as soon as it is checked**, in an update of
  its own: for an account with a second factor the answer may still be a missing
  code's 400 or a wrong code's 403. Wrong codes have a count of their own (ADR
  0056). A refresh leaves the count as it is.
- **Once the session has ended, every guess answers 401.** Guesses sent at once are
  all checked, some after another one ended the session. A right password was
  already refused then; a wrong one answered 403, and with a second factor a right
  one answered for its code, so the answers told a right guess from a wrong one.
- The minute's limit stays. It counts before the password is checked, so it bounds
  what a burst can add: at most 9 guesses counted, then one minute's limit at once
  (10 by default, at most 60; twice that across a minute's boundary).

**Why 10.** Each side of the number was looked up:

| Wrong passwords in a row | A guesser's chance | An owner who mistypes |
| --- | --- | --- |
| 1 | about 1.1% | |
| **10** | **about 1.8%** | 99% of login sessions at two universities took at most 10 attempts, wrong and right together |
| 1,000 | 4% to 15%, by the owner's language, with a dictionary made for it | |
| 432,000, before | more than a quarter of accounts | never ended |

- The chances are of the best guesser against a random account of 69 million Yahoo
  users (Bonneau, _The science of guessing_, IEEE S&P 2012: 6.5 bits for one guess,
  9.1 for ten, table V for a thousand, 17.6, about 200,000 guesses, for a quarter of
  the accounts). Pulse refuses the 20,000 most
  common passwords and those under 8 characters, so the same guesses should do worse
  here. Someone who knows the owner's passwords elsewhere does better, at any limit.
- The owner's side is measured in _Gossamer_ (Bohuk et al., USENIX Security 2022),
  which finds in it "empirical support for a standard choice for lockout
  threshold". A lower number gains little: from 10 guesses to 1 the chance falls by
  less than one point in a hundred.
- NIST SP 800-63B-4 allows at most 100 failures in a row for one password, permits
  less, and has a success clear them.

**Assumed**: people confirm a password at `/reauth` as they do at a login. Nothing
measures it before Pulse has users. The check, in `make psql`, over the 90 days
events are kept: the sessions ended this way, and those of them followed within an
hour by a login from the same address, which are probably owners:

```sql
SELECT count(*) AS ended, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM account_events l WHERE l.user_id = e.user_id AND l.action = 'login' AND l.address = e.address AND l.at BETWEEN e.at AND e.at + interval '1 hour')) AS probably_owners, (SELECT count(*) FROM account_events WHERE action = 'reauth') AS confirmations FROM account_events e WHERE e.action = 'reauth_session_ended';
```

| Where the count is kept | Gives | Costs |
| --- | --- | --- |
| **On the session's row** | it lives and ends with the session; survives a refresh and a restart of Redis; the ending and the count are one transaction | two updates of one row for a wrong password, beside an argon2 hash of tens of milliseconds |
| In Redis, beside the minute's count | no column | an expiry to choose, and a restart gives a thief 10 more guesses |
| Counted from the `reauth_failed` events | no column | events do not name their session |

| What too many wrong passwords end | Gives | Costs |
| --- | --- | --- |
| **The session they were typed in** | the thief loses what they stole; nobody else is touched | an owner who fails 10 times in a row logs in again |
| The account, until someone unlocks it | no more guesses anywhere | anyone holding one session locks the owner out |
| Nothing, but a daily limit per session | the owner's session goes on | the thief's too, with 300 guesses a month at 10 a day |

`failed_reauths` is added with a database default of 0: the previous release opens
sessions without it, and does not count. After a rollback nothing ends a session
this way, and the counts stay where they were.

Known limits:

- `/login` still allows 10 guesses a minute on an email someone knows, 14,400 a day,
  with no session at all (ADR 0016). This change takes away the guesses a stolen
  session added, and the session; it does not bound the guesses on an account.
- A person has at most 20 open sessions, so someone who stole them all has 200
  guesses. A new session needs the password.
- If the owner goes on using a session that was copied, each right password of
  theirs gives the thief 10 more, until one of the two refreshes with a used token.
- The owner is told by their activity, not by a mail.

When to revisit:

- **The 10.** Signal: in the query above, `probably_owners` above 1% of
  `confirmations`: people lock themselves out more often than the logins measured in
  Gossamer.
- **A bound per account.** Signal: ADR 0016's, `login_failed` on one email from many
  addresses for hours.
