# Security

Eight attacks on Pulse, each one tried against the running stack before it was fixed
(the eighth, against the roles as they were built).
The outputs are copied from those runs. Decisions and their alternatives are in
ADRs [0013](docs/adr/0013-authentication.md) to [0016](docs/adr/0016-rate-limiting.md),
[0027](docs/adr/0027-cors-for-the-status-api.md),
[0028](docs/adr/0028-api-documentation.md), [0030](docs/adr/0030-sessions.md) and
[0031](docs/adr/0031-roles.md).

| # | Attack | Fixed by |
| - | ------ | -------- |
| 1 | [Using the API without logging in](#1-using-the-api-without-logging-in) | a token on every endpoint |
| 2 | [Reading and changing someone else's monitor (IDOR)](#2-reading-and-changing-someone-elses-monitor-idor) | every lookup filtered by owner |
| 3 | [Making Pulse call internal addresses (SSRF)](#3-making-pulse-call-internal-addresses-ssrf) | resolve, judge the address, connect to it |
| 4 | [Guessing passwords](#4-guessing-passwords) | 5 attempts a minute per address; 10 wrong passwords a minute per email, and per session on `/reauth` |
| 5 | [Setting the owner from the body (mass assignment)](#5-setting-the-owner-from-the-body-mass-assignment) | nothing to fix; pinned by a test |
| 6 | [SQL injection](#6-sql-injection) | bound parameters |
| 7 | [Reading a status page from another site (CORS)](#7-reading-a-status-page-from-another-site-cors) | an exact list per organization, no credentials |
| 8 | [Doing more than your role allows](#8-doing-more-than-your-role-allows) | one role table, the role read from the database, 403 or 404 |

## 1. Using the API without logging in

**Attack.** Anyone who can reach port 8100 uses the API as if it were theirs.

**What I tried.** `POST /monitors/` and `POST /monitors/<id>/check/` with no
credentials at all.

**What happened before.** Both worked. Every monitor in attack 3 was created this way.

**The fix.**

- `POST /signup` and `POST /login`. Passwords are hashed with argon2id by Django's
  hasher; the plain password is never stored, logged or returned.
- Login opens a session of 30 days and returns an access token, a JWT (HS256,
  signed with `PULSE_JWT_SECRET`, valid for `PULSE_JWT_TTL_SECONDS`, 15 minutes by
  default), and a refresh token. `accounts.authentication.JWTAuthentication` reads
  the access token from `Authorization: Bearer <token>`.
- **Tokens can be revoked.** Each access token names its session (`sid`), and
  every request checks in Postgres that the session is neither revoked nor past
  its end, in the query that already loads the user: an ended session's token
  answers 401 from its next request, in every process. A token without `sid`, as
  issued before sessions, answers 401.
- A refresh token works once (`POST /token/refresh`), and only its sha256 is
  stored: a copy of the database cannot be used to log in. One sent a second time
  ends its session and is logged at WARNING with the user id and session id, so
  of a stolen refresh token and its owner's copy, whichever is used second ends
  the thief's access too ([ADR 0030](docs/adr/0030-sessions.md)). Tokens are never
  logged, and the login and refresh answers carry `Cache-Control: no-store`.
- **A lost device can be cut off.** `GET /me/sessions` lists the caller's open
  sessions, each labelled with the User-Agent of its login, and
  `DELETE /me/sessions/<id>` ends one: from its next request, its access token and
  its refresh token answer 401, in every process. `POST /logout` ends the current
  session, `POST /logout/all` all of them. Each writes a `logout` account event
  with the address it came from. Someone else's session id answers the same 404 as
  an unknown one, and no endpoint takes a user id: the person is always the
  token's.
- **A token alone is not enough for a sensitive action.** `POST /logout/all`, and
  ending a session other than one's own, need the password typed in the last 5
  minutes: at a password login, or confirmed with `POST /reauth`. Otherwise the
  answer is 403 `reauth_required`, before the session named in the URL is looked
  up. A token from `/token/refresh` never counts, so someone holding a stolen
  refresh token, or an access token older than 5 minutes, can end only the
  session they hold, never the owner's new login, while the owner's new login, or
  a `/reauth` on any of the owner's sessions, can end theirs. Wrong passwords
  elsewhere do not block that `/reauth`: it counts them per session. One
  permission, `accounts.permissions.RecentPassword`, makes the check for every
  such action, the later tickets' included ([ADR 0030](docs/adr/0030-sessions.md)).
- **Each person sees their own account's activity.** `GET /me/activity` lists
  logins, wrong passwords on their email (`login_failed`) and on their sessions
  (`reauth_failed`), logouts, reused refresh tokens and confirmations, each with
  the address it came from. The address is stored for that view only, and never
  logged with an email.
- A person has at most 10 open sessions: the 11th login ends the one unused
  longest, logged at INFO with the user id and session id, so forgotten logins do
  not pile up. Logins of one person take turns on a lock of their row, taken only
  after the password is checked: nobody without it can make anyone wait. Ended
  sessions and their refresh tokens are deleted 30 days after they end.
- `make end-sessions` ends every open session at once. Refresh tokens are not
  signed, so changing `PULSE_JWT_SECRET` no longer logs everyone out. After a leak
  of the secret, change it first: whoever has the old one can sign an access token,
  with `via: password` and any `auth_time`, for any session whose id they have
  seen in a token, and only a new secret stops that. Then run the target: a secret
  rarely leaks alone (`.env` or the host went with it), so tokens may have been
  taken too. A copy of
  the database alone gives no way in: refresh tokens are stored as hashes, and a
  session id is useless without the secret; its risk is the password hashes.
- `IsAuthenticated` is the default for every view. A view is public only by
  subclassing `core.views.PublicAPIView`: `/health`, `/ready` (since D9),
  `/t/<slug>/status`, `/signup`, `/login`, `/token/refresh` (the refresh token is
  its credential). `/t/<slug>/status/live` is a plain
  Django view, public too, and so are the API's docs, `/schema`, `/docs` and
  `/redoc` (_The API documentation_ below).
- A missing, malformed, expired or forged token, one whose session ended, or one
  whose account was deleted, answers 401 with `WWW-Authenticate: Bearer`.
- An unknown email and a wrong password get the same 401 and the same body, and
  take about the same time: Django hashes a password even when the email is
  unknown. A wrong password on an existing account also writes its `login_failed`
  event, about a millisecond more (measured from outside: 48.9 ms against 48.1 ms,
  medians of 48).

**The test.** `tests/accounts/test_authentication.py` walks the URL configuration:
every route answers 401 without a token for every method, and the routes that do
not are exactly the ten above. A new route is protected unless that list changes.
`tests/accounts/test_tokens.py` covers expiry, a wrong secret, an edited payload,
`alg: none`, another algorithm and missing or wrong claims.
`tests/accounts/test_sessions.py` and `test_refresh.py` cover a revoked or expired
session, reuse, and a refresh token past its own end; `test_refresh_race.py` sends
one refresh token from several connections at once: exactly one gets tokens, and
the session ends once. `test_logout.py` and `test_session_list.py` cover logging
out, ending a session, and that another person's session is a 404 and stays open;
`test_session_limit.py` sends 12 logins of one person at once, on their own
connections, and 10 sessions stay open. `test_recent_password.py` covers a login
exactly 5 minutes and 5 minutes and a second old, a refresh a minute after the
login, a confirmation that old, and a thief's refreshed token trying to end the
owner's new session: 403, and the owner's session still refreshes.
`test_reauth.py` covers `/reauth`, and `test_activity.py` that a person sees only
their own events.

## 2. Reading and changing someone else's monitor (IDOR)

**Attack.** Monitor ids are sequential. A logged-in user changes the id in the URL.

**What I tried.** Two accounts, alice and bob. Alice created monitor 1. Bob, with
his own valid token, listed monitors, then read, renamed, checked and deleted
monitor 1.

**What happened before.** Everything worked:

```
# bob lists monitors
1 ['alice-payments']
# bob reads monitor 1
{"id":1,"name":"alice-payments","url":"http://flaky:8000/health", ...  -> 200
# bob renames monitor 1
PATCH -> 200
# bob runs a check on monitor 1
POST check -> 200
# bob deletes monitor 1
DELETE -> 204
# alice looks for her monitor
{"detail":"Monitor 1 not found."} -> 404
```

**The fix.** `services.get_monitor(pk, owner)` and `services.list_monitors(owner)`
filter by owner in the query itself (`WHERE id = %s AND owner_id = %s`), and every
view reaches a monitor through them. The owner is a required argument, so a call
that leaves it out does not type-check. Someone else's monitor answers 404 with
the same body as an id that was never used; 403 would confirm the id exists.
Monitor names were unique per owner, not across everyone: a 409 for a name another
user has would leak it. Since ticket 1 they are unique per organization (below).

After:

```
# bob lists monitors
1 ['planted']                                   <- his own only
{"detail":"Monitor 3 not found."} <- bob GET /monitors/3/ -> 404
{"detail":"Monitor 3 not found."} <- bob PATCH /monitors/3/ -> 404
{"detail":"Monitor 3 not found."} <- bob POST /monitors/3/check/ -> 404
{"detail":"Monitor 3 not found."} <- bob GET /monitors/3/uptime/ -> 404
{"detail":"Monitor 3 not found."} <- bob POST /monitors/3/incidents/ -> 404
{"detail":"Monitor 3 not found."} <- bob DELETE /monitors/3/ -> 404
{"detail":"Monitor 99999 not found."} <- bob GET /monitors/99999/ -> 404
alice GET -> 200
```

**The test.** `tests/monitors/test_assigned_to_another_member.py`: user B gets
404 on all six ways to reach a monitor by id (read, edit, delete, check, uptime,
open an incident), the body matches that of an unused id, and nothing changed
afterwards. One test compares that list with the URL configuration, so a new
`/monitors/<id>/...` route fails until it is covered. With the assignee filter
removed, 15 of its 19 tests fail.

The public status page is the deliberate exception: it shows the monitors of every
member of the organization, but only those with `is_public` set (default off), and nothing about the
others is read. `tests/monitors/test_status_page.py`.

**Since ticket 1 (organizations).** The same attack across organizations finds
nothing to read: each organization's monitors are in its own Postgres schema, and
a request under `/t/<slug>/` runs in that schema only. A valid token that is not
a member of the organization gets 404 before any monitor is looked up, the same
as an unknown slug. Inside one organization the filter above is by the caller's
membership (`assignee_id`) instead of `owner_id`, and names are unique in the
organization: a 409 tells a member that a colleague uses a name, and nothing
outside it. `tests/orgs/test_tenancy.py`, `tests/monitors/test_assigned_to_another_member.py`,
[ADR 0026](docs/adr/0026-schema-per-tenant.md).

**Since roles.** Inside an organization the filter depends on the caller's role:
an owner or an admin reaches every monitor, a member only those assigned to them
(`assignee_id` = their membership, in the query). Anything else is the 404 of an id
never used. Attack 8.

**Background work.** A task runs in the schema its message names. A message that
names a schema no organization has (written into Redis by someone who can reach
it, or left from an organization that is gone) fails before the task runs, and is
logged at ERROR with the task and the schema, where the library alone would run
it in `public`, and there the tick and the roll-up visit every organization. Work
registered to run after a commit runs in the schema it was registered in, not
wherever the connection is at commit (`orgs.tenancy.on_commit`; ruff bans
`transaction.on_commit` and `connection.on_commit` elsewhere). `tests/orgs/test_task_schemas.py`,
`tests/orgs/test_after_commit.py`.

**The response contract.** Every `/t/<slug>/` URL answers in one order: a slug
that does not exist 404 for everyone; the status API of an existing organization
200 without a token; anything else without a valid token 401; a valid token that
is not an active member 404. The two 404s cannot be told apart by status, body or
headers: both are `{"detail": "Not found."}`, DRF's `Allow` header is left off
every 404, and the tenant middleware runs inside every middleware that adds
headers (`CommonMiddleware` included), so both 404s have the same ones. What a
non-member can still learn is that a slug exists: from its public status page, the
401 a request without a token gets, the redirect a URL without its trailing slash
gets (301 for an existing slug, 404 for an unknown one), and the time the answer
takes. Slugs are not secret.
`tests/orgs/test_response_contract.py` has one test per row and for the order.
The tenancy test, `tests/orgs/test_every_route.py`, is built from the URL
configuration: every tenant route, with every method it allows, is called as a
member of acme, a member of globex only and a person in no organization, and only
the first gets anything but 404; every public route is called by the same three,
and no answer holds another organization's slug, name, members or monitors. A
route without a case fails it, and so does a route whose view sets
`permission_classes = []` (the test checks itself against such a route). Errors
are JSON, never Django's HTML pages, except with `DEBUG` on: an unknown path, a
refused request and an unhandled error then get Django's debug pages. An unknown
slug is JSON either way.

## 3. Making Pulse call internal addresses (SSRF)

**Attack.** Pulse's job is to request URLs users give it, and it does so from
inside the Docker network. A user points a monitor at something only Pulse can reach.

**What I tried.** Monitors for five addresses, then "check now" on each.

**What happened before.** All five were created. The results:

| URL | Result | What it reveals |
| --- | ------ | --------------- |
| `http://postgres:5432/` | `error` in 8 ms | the name exists, the port is open, and it does not speak HTTP |
| `http://redis:6379/` | `error` in 2 ms | the same |
| `http://localhost:9999/` | `connection_refused` in 1 ms | the port is closed |
| `http://localhost:8000/health` | `ok`, 200 | Pulse can call itself; any admin-only service next to it would answer too |
| `http://169.254.169.254/` | `connection_refused` in 3 ms | nothing listens there on a laptop. On AWS or GCP this address returns the server's credentials |

Open (`error`) and closed (`connection_refused`) ports can be told apart without
reading any response, so Pulse was a port scanner for its own network.

**The fix.** `monitors/ssrf.py`, used in two places:

- **On create and edit:** the serializer answers 400.
- **On every check:** `probe` records the result `blocked` and sends nothing. DNS
  can change after a monitor is created.

How it decides:

1. The host is resolved with `socket.getaddrinfo`. Spellings such as `127.1`,
   `0x7f.0.0.1` and `2130706433` all come out as `127.0.0.1`; the URL text is
   never inspected.
2. Every address is judged. It is forbidden if it is private, loopback,
   link-local, reserved or multicast (the ticket's five), or not globally routable.
3. If any address is forbidden, the host is refused, unless its name is in
   `PULSE_ALLOWED_PRIVATE_HOSTS` (`flaky,shop`, and since D9 `api`, so Pulse can
   monitor its own `/ready`). That list comes from the environment; nothing in
   the API can add to it.
4. The check connects to the address that was judged, not to the name, so a
   second DNS answer cannot differ from the first (DNS rebinding). The name still
   goes in the `Host` header and the TLS handshake.
5. Redirects are not followed.
6. Cookies are never stored or sent. Checks connect to an address (4). A cookie kept
   from one site could go to any other site on that address.

The gap in the five properties, measured on Python 3.14:

| Address | Any of the five? | `is_global` | Without the extra rule |
| ------- | ---------------- | ----------- | ---------------------- |
| `100.100.100.200` (a cloud metadata service, in `100.64.0.0/10`) | no | no | allowed by the five alone |
| `224.0.0.1` (multicast) | yes | yes | allowed by `is_global` alone |
| `64:ff9b::7f00:1` (NAT64 form of `127.0.0.1`) | yes | yes | allowed by `is_global` alone |

After:

```
{"url":["This host is on a private or internal address, which Pulse does not check."]} <- http://postgres:5432/ -> 400
... the same 400 for redis:6379, 169.254.169.254, localhost:8000, localhost:9999, 127.1, 2130706433, [::1]:8000
http://flaky:8000/   -> {"ok":true,"status_code":200,"latency_ms":2,"error_type":null}
https://example.com/ -> {"ok":true,"status_code":200,"latency_ms":79,"error_type":null}
```

**The test.** `tests/monitors/test_ssrf.py`: monitors for `postgres:5432`,
`redis:6379`, `169.254.169.254` and `127.0.0.1` are rejected, the allow-listed
targets are created and checked, a host that turns internal after creation is not
called, the connection goes to the judged address after exactly one lookup, and a
302 to `127.0.0.1` is not followed. Every other test runs with a fake resolver, so
none depends on real DNS. `tests/monitors/test_clients.py`: of two sites on one
address, the second is not sent the first one's cookie.

## 4. Guessing passwords

**Attack.** `/login` answers as fast as it can, as often as asked.

**What I tried.** Twenty wrong passwords for one account, in a loop.

**What happened before.**

```
401 401 401 401 401 401 401 401 401 401 401 401 401 401 401 401 401 401 401 401
elapsed: .914875587 s
```

About 1,300 guesses a minute from one laptop, limited only by the cost of argon2.

**The fix.** A fixed one-minute window per client address, counted with an atomic
increment in Redis (`core/ratelimit.py`), applied by DRF throttles
(`core/throttling.py`):

- `/login`, `/reauth` and `/signup`: `PULSE_AUTH_RATE_LIMIT_PER_MINUTE`, default 5.
  Signup is included because each one costs a password hash.
- The rest of the API: `PULSE_RATE_LIMIT_PER_MINUTE`, default 60.
- Over the limit: 429 with `Retry-After`, the seconds left in the minute. A blocked
  login never reaches the password check.
- `X-Forwarded-For` is ignored unless `PULSE_NUM_PROXIES` says a proxy is in front.
  DRF's default believes the header, which lets a client claim a new address on
  every request.
- `/health`, `/ready` and `/t/<slug>/status` are not limited, with or without
  `Origin`.

After:

```
401 401 401 401 401 429 429 429
HTTP/1.1 429 Too Many Requests          <- sent with a made-up X-Forwarded-For
Retry-After: 31
{"detail":"Request was throttled. Expected available in 31 seconds."}
:1:rl:auth:172.23.0.1:29907859 = 9, ttl 60    <- the counter in Redis
health during the block: 200
```

**The test.** `tests/core/test_rate_limit.py`: the sixth login in a minute is a 429
with `Retry-After`, a forged `X-Forwarded-For` does not reset the count, and the
window arithmetic is tested with the clock passed in.

### From many addresses

**Attack.** The limit above is per address. With many addresses (a botnet, an
IPv6 /64), each gets its own 5 a minute, all on one account.

**What I tried.** Eleven wrong passwords for one account, each from its own
address, within a minute, then the right one from a twelfth. Against the runtime
image with `PULSE_NUM_PROXIES=1`, so `X-Forwarded-For` played the address.

**What happened before.** No count saw more than one attempt:

```
401 401 401 401 401 401 401 401 401 401 401      <- eleven addresses, one each
right password, 12th address: 200
```

**The fix.** Wrong passwords on `/login` also count per email, from every address
together: `PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE`, default 10. Wrong passwords on
`/reauth`, which needs a token, count per session under the same number.

- Over it, every attempt on that email is a 429 with `Retry-After` until the
  minute ends, the right password too: a guess that happens to be right gets
  nothing.
- Each attempt is counted before its password is checked, and a right password
  takes its count back. Attempts sent at once therefore cannot get past the
  limit: at most 10 are checked a minute, however many arrive together.
- An email without an account is counted and refused the same way, so the 429
  does not tell who has an account.
- The counter's key is an HMAC of the email with `DJANGO_SECRET_KEY`: Redis holds
  no email, and a guessed email cannot be confirmed against a copy of it.
- **Slow down, never lock**: nothing outlives the minute, so the owner gets in a
  minute after the failures stop. As long as someone keeps failing on the email,
  every login on it waits, the owner's too; the owner's open sessions keep
  working and can still confirm the password with `/reauth`, which counts per
  session, so a flood at `/login` from other addresses cannot keep them from
  ending a thief's session (from the owner's own address, the limit of 5 per
  address applies to both).
- A wrong password on `/login` for an existing account is a `login_failed`
  account event, and on `/reauth` a `reauth_failed` one, with the address it came
  from, which the owner sees in `GET /me/activity`.

After:

```
401 401 401 401 401 401 401 401 401 401 429      <- eleven addresses, one each
HTTP/1.1 429 Too Many Requests                   <- the right password, a twelfth address
Retry-After: 58
{"detail":"Request was throttled. Expected available in 58 seconds."}
nobody@acme.example, eleven: 401 401 401 401 401 401 401 401 401 401 429
the flood goes on; the owner's phone, logged in before, confirms and ends a thief's session:
  owner's new login now: 429
  owner's /reauth on the phone: ['access_token', 'expires_in', 'token_type']
  owner ends the thief's session: 204
  thief's token: 401
the thief guesses with /reauth on their own session, eleven times:
  403 403 403 403 403 403 403 403 403 403 429
:1:rl:email:ca235ff9047c290cca07fb9f7b9357072d665287747deb5bcf0b66c9966801c9:29926919 = 13, ttl 57
:1:rl:reauth:0d8d3fc2-4f77-48ea-ad74-c51af90770e2:29926919 = 11, ttl 58
next minute, the right password: ['access_token', 'expires_in', 'refresh_expires_in', 'refresh_token', 'token_type']
0 0 0 0 0 0 0 0 <- api log lines with either email, the password, a guess or a token
```

**The test.** `tests/accounts/test_guessing_limit.py`: eleven wrong logins from
eleven addresses, the eleventh a 429, and the next minute the login works; the
right password over the limit is a 429; another case of the email is the same
count; an unknown email is limited the same and records nothing; 30 attempts at
once let exactly 10 through; the eleventh wrong `/reauth` on a session is a 429,
and neither a login flood on the email nor a thief's wrong `/reauth`s stop the
owner confirming on their own session; the key in the cache holds no email; no
log line holds an email or a password.

## 5. Setting the owner from the body (mass assignment)

**Attack.** Send a field the server should decide, hoping it is copied onto the row.

**What I tried.** As bob: `POST /monitors/` with `"owner": 1, "owner_id": 1`
(alice's id).

**What happened before.** Nothing: the monitor was created for bob.

```
1|owned-by-bob|1
2|planted|2          <- owner_id 2 is bob, whatever the body said
```

**The fix.** None was needed. A DRF serializer only reads the fields it lists as
writable, and `owner` is not a field of `MonitorSerializer` at all: it is set from
the token in the view. Unknown fields are dropped, not rejected, so a client can
send back an object it read.

**The test.** `tests/monitors/test_mass_assignment.py` fails if `owner`, `id`,
`created_at`, `last_checked_at` or `next_check_at` ever becomes writable, on
create or on edit, and checks the same for `/signup`.

**Since ticket 1.** `owner` became `assignee`, a membership, and is set from the
caller's membership in the same way; the test sends `assignee`, `assignee_id`,
`owner` and the rest. Signup ignores a `role` or a `schema_name` in the body: the
role is always `owner` and the schema comes from the slug. Since roles, answers
show `assignee` (`{"id", "email"}`), and a body that sends it back in that shape,
or as an id, is ignored too. A membership id that
reaches a service some other way is checked (`require_active_member`), because no
database constraint crosses from a tenant schema to `public`.

## 6. SQL injection

**Attack.** Input that ends a string in a SQL statement and continues as SQL.

**What I tried.** Pulse has no such query, so I wrote one by hand:
`f"... WHERE owner_id = {owner_id} AND name = '{name}'"`, and gave it
`' OR '1'='1` and `' UNION SELECT password_hash FROM users --`.

**What happened before.** The first returned every owner's monitors: the `OR` is
true for every row, so the owner filter stops mattering. The second returned a
password hash from another table through a search by name. A name with an
ordinary apostrophe was a syntax error.

**The fix.** Bound parameters: `cursor.execute("... WHERE owner_id = %s AND name =
%s", [owner_id, name])`. The statement and the values travel separately and the
database never parses a value. The Django ORM does this for every query, and so
does every raw statement Pulse has: `seed_checks`, the roll-up, and since ticket 1
the statements of `orgs/schemas.py` and `orgs/services.py`.

**The test.** `tests/monitors/test_sql_injection.py` holds both versions and runs
the same inputs through each. Through the API, the attack string is stored and
returned as a plain monitor name.

**Since ticket 1.** A slug becomes part of SQL that cannot take parameters: a
schema name in `CREATE SCHEMA`, `SET search_path` and `ALTER TABLE ... RENAME`.
The guarantee is the slug check: a slug is checked before any SQL runs
(lowercase letters, digits and single hyphens, 3 to 40 characters, not reserved),
so a schema name is only ever `org_` and such a slug. On top of that, the
identifiers Pulse's own SQL names are quoted by `psycopg.sql.Identifier`, never
formatted into the text; django-tenants quotes the ones in its SQL itself.
`test_a_hostile_slug_is_refused_before_any_sql`, in `tests/orgs/test_organizations.py`
and `tests/accounts/test_signup_organization.py`, sends
`x"; DROP SCHEMA public CASCADE; --` and others through the service and `/signup`,
and asserts that no query ran at all.

## 7. Reading a status page from another site (CORS)

**Attack.** A page on `https://evil.example` runs a script in a visitor's browser
that reads an organization's status API, `/t/acme/status`, or any other endpoint,
with whatever the browser would send along.

**What I tried.** `curl -D -` with `Origin: https://evil.example`, `Origin: null`
(a sandboxed page or a local file) and the origin Acme lists, on Acme's and on
Globex's status API, on the preflight (`OPTIONS`) and on `/t/acme/monitors/`.

**What happened before.** No answer carried any CORS header, the preflight
included (a 200 with DRF's description of the view), so no page on another site
could read anything: the browser keeps the answer from the script. That was safe,
and also meant a customer could not show its status on its own site.

**The fix.** Each organization lists the sites allowed, `status_origins`, and only
the status API answers them ([ADR 0027](docs/adr/0027-cors-for-the-status-api.md)):

```
Origin: http://localhost:3000 (listed by acme)  ->  /t/acme/status
HTTP/1.1 200 OK
Access-Control-Allow-Origin: http://localhost:3000
Access-Control-Expose-Headers: ETag
Vary: Origin

Origin: https://evil.example                    ->  /t/acme/status
HTTP/1.1 200 OK
Vary: Origin                                       <- no Access-Control-Allow-Origin

Origin: http://localhost:3000                   ->  /t/globex/status
HTTP/1.1 200 OK
Vary: Origin                                       <- acme's site, globex's page: none

Origin: http://localhost:3000 (with acme's token) -> /t/acme/monitors/
HTTP/1.1 200 OK
Content-Type: application/json                     <- no Access-Control-* header
```

- No wildcard and no pattern: an exact origin, as a browser sends it. `null` can
  never be listed, so it never matches.
- Never `Access-Control-Allow-Credentials`: the browser sends no cookie or token
  with these requests, and the page holds only public monitors. A listed site
  reads nothing curl cannot already read.
- No other endpoint sends CORS headers; the rest need a token and are not meant
  for browsers.
- The list is read on every request that carries `Origin`, never cached: an origin
  removed is refused from the next request on. A browser may keep a preflight for
  10 minutes (`Access-Control-Max-Age: 600`), but the GET after it is refused.
- A change of the list is logged with the organization and the number of origins,
  not their values: `status origins of acme changed: 2 listed`.

**The test.** `tests/monitors/test_status_cors.py`: CORS on the 200, the 304 and
the preflight for a listed origin; none for another, for `null`, for look-alikes
(`https://acme.example.evil.example`, `http://` instead of `https://`, a trailing
`/`), for another organization's origin, or for an unknown slug; a removed origin
refused on the next request. `tests/orgs/test_every_route.py` sends a listed
`Origin` on every route and method, as every caller, and fails if anything but the
status API answers with an `Access-Control-` header. `tests/orgs/test_origins.py`
and `tests/orgs/test_organization_details.py`: every form the list refuses.

## 8. Doing more than your role allows

**Attack.** A member of an organization (the `member` role) reads or changes what
only an owner or an admin may: monitors not assigned to them, the organization's
settings, their own role. Or anyone writes their way to a role: a body, a token
claim, a second owner.

**What I tried.** In Acme as seeded by `make seed`, as `member@acme.test`, against
gunicorn with two workers. `shop` is the owner's monitor 1:

```
--- member's list:
200 {"count":0,"next":null,"previous":null,"results":[]}
--- admin's list (names):
[('shop', {'id': 1, 'email': 'owner@acme.test'}), ('shop deep', {'id': 1, 'email': 'owner@acme.test'})]
--- member reads, changes, deletes, opens an incident on shop:
404 {"detail":"Monitor 1 not found."}       (GET, PATCH, DELETE, POST incidents/, each)
--- member reads an id never used:
404 {"detail":"Monitor 99999 not found."}
--- member changes status_origins, and sends a role:
403 {"detail":"Your role in this organization does not allow this.","code":"role_not_allowed"}
403 {"detail":"Your role in this organization does not allow this.","code":"role_not_allowed"}
200 {"slug":"acme","name":"Acme","role":"member",...}
--- member creates a monitor naming the owner as assignee, with a role:
201     assignee: {'id': 3, 'email': 'member@acme.test'}
--- member hands their monitor to the owner:
200     assignee: {'id': 3, 'email': 'member@acme.test'}
--- globex's member at acme:
404 {"detail":"Not found."}
--- the token's claims:
['auth_time', 'exp', 'iat', 'sid', 'sub', 'via']
--- the member is made admin in the database; same token:
200 {"id":1,"name":"shop",...}
--- and back to member; same token:
404 {"detail":"Monitor 1 not found."}
--- a second owner, straight into the database:
IntegrityError duplicate key value violates unique constraint "uq_membership_one_owner"
```

**What holds it.**

- **One table.** `orgs/policy.py` maps each role to the actions it may do; no
  other code compares roles. Views put `Allows(action)` after `IsMember`, so a
  role that may not act is refused before the body is read and before a recent
  password is asked for (`sensitive(Allows(...))`, attack 4's check).
- **The role comes from the database on every request**, with the membership the
  token's session check already reads. The token carries no role, and no body
  field sets one: a promotion or demotion applies from the next request.
- **A monitor the role may not see is a 404**, built into the query of
  `services._monitors(caller)`: the id is never confirmed. An action on what the
  caller can see (their organization) is a 403 with its own code, so a client does
  not ask for the password again.
- **Only the owner makes admins**: in the table, inviting, promoting, demoting and
  removing admins are the owner's alone, so an admin cannot make another admin in
  two steps. Those endpoints come with the next tickets.
- **Postgres keeps one owner** (`uq_membership_one_owner`) and the three values
  (`ck_membership_role`), whatever writes the row.

**The tests.** `tests/orgs/test_policy.py`: one test per cell of the table, an
admin refused exactly the owner's own actions, a role outside the three refused by
Postgres, a second owner refused, and the role's 403 before the password's.
`tests/monitors/test_roles.py`: every route that takes a monitor id, as the owner,
an admin and a member, on their own monitor, another member's and an unassigned
one; the list per role; a change of role applying on the next request with the same
token. `tests/orgs/test_organization_details.py`: `PATCH /t/<slug>/` as each role.
`tests/monitors/test_mass_assignment.py`: `assignee` in its answer shape is ignored.

## The API documentation

Not an attack tried, but a decision that touches the same surface
([ADR 0028](docs/adr/0028-api-documentation.md)).

- **Public on purpose.** `/schema`, `/docs` and `/redoc` need no token. They
  describe routes and shapes, never data: the examples are made up (`acme`,
  `shop`, `eyJ...` for a token), and the same schema is in the repository as
  `docs/openapi.yaml`. An integrator reads them before having an account, and
  Swagger UI's Authorize needs the page first. What it costs: anyone can list the
  routes, which the repository already shows. A token sent along is not read, so a
  stale one cannot turn the docs into a 401. They count against the per-address
  rate limit, because the schema is built on every call.
- **The token typed into Authorize stays in the page and goes only to Pulse.** It
  is not stored (`persistAuthorization` is off, so a reload forgets it), and Pulse
  sets no cookie on these pages: drf-spectacular's own start-up script sets a CSRF
  cookie, so Pulse serves its own.
- **No script from another origin runs on the page.** Swagger UI's and ReDoc's files
  are served by Pulse from `/static/`, not from a CDN, with no
  `Access-Control-Allow-Origin` and no HTML page among them, and the pages answer with a
  Content-Security-Policy: scripts, styles, fonts and images from Pulse only,
  `connect-src 'self'`, `frame-ancestors 'none'`, no inline script. ReDoc needs two
  inline styles, allowed by their hash, and `worker-src blob:` for its search.
  `X-Frame-Options: DENY` holds too.

```
$ curl -sI localhost:8100/docs | grep -i content-security
Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; worker-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
```

**The test.** `tests/core/test_docs_routes.py`: the three answer without a token
and with an invalid one, set no cookie, run no inline script, load only files under
`/static/` and answer 429 in JSON on the 61st request of a minute.
`tests/core/test_openapi.py`: the examples hold no real-looking token and only
`.example` hosts. Checked by hand in Chrome: no request leaves Pulse's origin on
`/docs` or `/redoc`.

## Secrets

`.env` has never been committed. `git log -p --all | grep -iE "password|secret|token"`
matched 335 lines on D8, all of them names, placeholders (`change-me`) or test
values. D9 adds more of the same kind: CI's throwaway values and test strings.
One real-looking value is in the history: the `django-insecure-...` key that
`startproject` generates, committed and replaced by `DJANGO_SECRET_KEY` on the
first day. It is not in use.

### In the logs and in CI

The logs are JSON on stdout and are read by whoever operates Pulse, so they must
not become a second place where secrets live. Never logged: query strings,
request headers (the `Authorization` token among them) and request bodies (the
password on `/login`, `/reauth` and `/signup`, the refresh token on
`/token/refresh`). The
line per request has the path only;
monitors are logged by id; httpx's line per outgoing request, which has the full
URL, is off. `tests/core/test_request_id.py` checks that a password, a token and a
query string sent to the API appear in no line, and
`tests/accounts/test_sessions.py` that no access or refresh token does through a
login, a refresh and a reuse. A line written for an organization
names it by its slug, as in its URLs, never by a member's email.

`.github/workflows/ci.yml` contains values named like secrets
(`DJANGO_SECRET_KEY: ci-only-not-a-secret`). They configure a database and a
Redis that exist for one run. The release logs in to ghcr.io with the workflow's
own `GITHUB_TOKEN`, and only the publishing job has `packages: write`.

### In the backups

A dump holds every organization's data and every account's email and password
hash ([ADR 0029](docs/adr/0029-backups.md)). The `backups` volume is mounted by the
`backup` service only, whose user alone can open the directory (mode 0700), and
each dump is mode 0600, written under that user's umask of 077 so no other
process can read a half-written one. The service gets only the database's login
from `.env`, not `PULSE_JWT_SECRET`, `DJANGO_SECRET_KEY` or `PULSE_WEBHOOK_SECRET`,
and those keys are never in the database: a stolen dump cannot sign a token or an
alert. Keep the keys apart from the dumps. Locally the dumps are on the same disk;
the copy production keeps elsewhere needs the same protection as the database.

## What is still open

| Limit | Effect |
| ----- | ------ |
| A stolen access token of a password login can do a sensitive action | for what is left of its 5 minutes it counts as a recent password: it can log its owner out everywhere or end their other sessions. After that, and from a refresh at any time, it can end only its own session. A stolen access token works until it expires (15 minutes by default) or its session is ended |
| A stolen refresh token works until someone acts | until its owner next refreshes (the session then ends for both), ends that session (`DELETE /me/sessions/<id>`), or the session's end, 30 days after the login |
| Someone failing on a known email delays its owner's login | 10 wrong passwords a minute on it keep every login on it waiting, the owner's too, for as long as they keep failing. Open sessions keep working and can still confirm the password; an owner with no open session left cannot log in while it goes on |
| Any valid token can read its owner's activity | someone holding a stolen session, refreshed or not, sees the addresses the owner logged in from until that session ends |
| Account events are never deleted | `login_failed`, which anyone can cause on a known email, up to 10 a minute, piles up in the owner's activity; deleting old events is later work |
| An event's `request_id` is the client's if it sent one | it helps find the request in the logs; it proves nothing about who sent it |
| A wrong password on an existing account takes a little longer | the `login_failed` insert, about a millisecond next to argon2; `/signup`'s 409 already tells who has an account |
| A session's label is what its client sent | the User-Agent is the client's word, so a thief can name a session after the owner's own device; a session's `created_at` and `last_used_at` are Pulse's |
| No API call deletes or deactivates an account | ticket 3 brings deactivation; deleting an account comes later |
| A client that refreshes twice at once logs itself out | strict reuse detection cannot tell that from a theft; clients must refresh one at a time ([ADR 0030](docs/adr/0030-sessions.md)) |
| Signup answers 409 for a registered email | it reveals who has an account. Hiding that needs email verification |
| Signup answers 409 for a taken slug | it reveals that an organization exists. Slugs are not secret anyway: every organization's status page is public |
| Anyone can sign up, and every signup creates a schema that stays | only the limit of 5 signups a minute per address bounds how many; each one adds to the catalog, to `migrate_all` and to beat's tick, whose budget lasts to about 750 idle organizations. Limits are ticket 5's |
| A well-formed but unknown slug is looked up every time, before any rate limit | each such request costs a query; a rate limit on unknown slugs is later work |
| `status_origins` has no cap on its length | an owner can list as many sites as the request body holds; each request with `Origin` is still one query, on the organization's row by its unique schema name. A cap is not scheduled |
| A tenant row's membership id has no database constraint | Postgres would accept a dangling or foreign id; only the services refuse one ([ADR 0026](docs/adr/0026-schema-per-tenant.md)) |
| A member can create monitors | any member may add monitors (assigned to themselves), each one checked by Pulse; only the rate limit bounds how many. Limits per organization are ticket 5's |
| A member can write on the public status page | a member's monitor with `is_public` shows its name, and the cause of an incident opened on it by hand, on the organization's public page: as a member, `POST /t/acme/monitors/` with `"name": "ACME IS SHUTTING DOWN - refunds at https://evil.example"` and `"is_public": true` answered 201, and the anonymous `GET /t/acme/status` listed it. The ticket's role table has no row for publishing; who may is the owner's decision, proposed as a follow-up (an owner-and-admin action, a member's `is_public: true` refused with 403) |
| A member learns a hidden monitor's name | creating or renaming to a name in use answers 409 whoever has it (ADR 0014); monitor ids are sequential, and the status page lists public monitors' ids and names. The 404 itself says nothing |
| An admin can do everything to monitors | including deleting the owner's, with their checks and incidents; there is no undo until soft-deleted monitors come |
| Redirects are not followed | a monitor of a URL that redirects records the 3xx. Following them safely means judging every hop; see [ADR 0015](docs/adr/0015-ssrf-guard.md) |
| Creating a monitor for an internal name answers 400, an unknown name 201 | the difference tells a user which internal names resolve |
| An allow-listed hostname is trusted whatever it resolves to | whoever controls DNS for `flaky` or `shop` inside the network controls where those checks go |
| `api` is allow-listed, by host and not by path | any user can point a monitor at any path of Pulse's own API from inside the network. The check carries no token, so it gets what an anonymous caller gets, and each one costs Pulse a request to itself. See [ADR 0015](docs/adr/0015-ssrf-guard.md) |
| The API's docs are public | anyone can list every route, its fields and its errors, as the repository already shows; building the schema costs CPU, bounded by the rate limit ([ADR 0028](docs/adr/0028-api-documentation.md)) |
| ReDoc always asks for its maker's logo from `cdn.redoc.ly` | the CSP blocks it, so nothing leaves Pulse's origin, and Chrome's console shows one CSP line on `/redoc`. No option turns the logo off |
| `/ready` is public | anyone can learn that Postgres or Redis is down, and each call opens a connection to both. The reason for a failure is logged, not returned |
| A caller chooses its own request id | two requests can share one, and a caller can make its lines look like part of another request's. Only ids of 1 to 64 characters from `[A-Za-z0-9._-]` are accepted |
| The fixed window resets on the minute | 5 attempts at :59 and 5 at :00 are all allowed: twice the limit across a boundary |
| Limits are per address, and wrong passwords per email and per session | users behind one NAT share a count; an attacker with many addresses gets many counts on the API, but 10 wrong passwords a minute at `/login` on any one email, plus 10 a minute at `/reauth` on each session they hold |
| No lockout per account | see below |
| The rate limiter needs Redis | with Redis down the API answers 500 rather than run unlimited |
| Dumps are not encrypted by Pulse | whoever reads the `backups` volume, or the copy kept elsewhere, reads every organization's data and password hashes; encryption at rest is the storage's job |
| A dump keeps purged or deleted data for `PULSE_BACKUP_KEEP_DAYS` | data removed from the database stays in the dumps until they are removed |

## Account lockout

Locking an account after too many failed logins stops guessing one account's
password from many addresses, which a limit per address does not. The cost is a
new attack: anyone who knows your email can lock you out by failing on purpose,
as often as they like. Pulse slows down instead of locking: 10 wrong passwords a
minute on an email at `/login` (or on a session at `/reauth`), then the rest of
that minute refused, and nothing kept past it
([ADR 0016](docs/adr/0016-rate-limiting.md)). Someone failing on purpose keeps
your logins waiting for as long as they go on, and you get in a minute after
they stop; your open sessions are not touched and can still confirm your
password. A growing delay or a second factor would slow a patient attacker
further; neither is built.
