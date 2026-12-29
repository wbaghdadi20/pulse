# Security

Eight attacks on Pulse, each one tried against the running stack before it was fixed.
The outputs are copied from those runs. Decisions and their alternatives are in
ADRs [0013](docs/adr/0013-authentication.md) to [0016](docs/adr/0016-rate-limiting.md),
[0027](docs/adr/0027-cors-for-the-status-api.md),
[0028](docs/adr/0028-api-documentation.md), [0030](docs/adr/0030-sessions.md),
for API keys [0039](docs/adr/0039-limits-as-data-and-api-keys.md) and, for invites,
[0040](docs/adr/0040-invites-without-email.md).

| # | Attack | Fixed by |
| - | ------ | -------- |
| 1 | [Using the API without logging in](#1-using-the-api-without-logging-in) | a token on every endpoint; a script's API key, under `/t/<slug>/` only |
| 2 | [Reading and changing someone else's monitor (IDOR)](#2-reading-and-changing-someone-elses-monitor-idor) | every lookup filtered by owner |
| 3 | [Making Pulse call internal addresses (SSRF)](#3-making-pulse-call-internal-addresses-ssrf) | resolve, judge the address, connect to it |
| 4 | [Guessing passwords](#4-guessing-passwords) | 5 attempts a minute per address; 10 wrong passwords a minute per email, and per session on `/reauth`; 10 wrong API keys a minute per address |
| 5 | [Setting the owner from the body (mass assignment)](#5-setting-the-owner-from-the-body-mass-assignment) | nothing to fix; pinned by a test |
| 6 | [SQL injection](#6-sql-injection) | bound parameters |
| 7 | [Reading Pulse from another site (CORS)](#7-reading-pulse-from-another-site-cors) | nothing to fix; CORS on the public status API only, never credentials |
| 8 | [Using a stolen token](#8-using-a-stolen-token) | sessions checked on every request; refresh tokens that work once; ending a lost device's session |

## 1. Using the API without logging in

**Attack.** Anyone who can reach port 8100 uses the API as if it were theirs.

**What I tried.** `POST /monitors/` and `POST /monitors/<id>/check/` with no
credentials at all.

**What happened before.** Both worked. Every monitor in attack 3 was created this way.

**The fix.**

- `POST /signup` and `POST /login`. Passwords are hashed with argon2id by Django's
  hasher; the plain password is never stored, logged or returned.
- **Customer organizations are created by the operator** (`make create-organization`,
  [ADR 0049](docs/adr/0049-closed-signup-and-operator-created-organizations.md)), with
  no member and an invitation for the first owner, who sets their own password by
  signing up or accepting with it: the operator never knows it. The commands run in
  the `api` container, so only a host administrator can run them; no route reaches
  them. Without an invitation `POST /signup` answers 403 `signup_closed`, after the
  auth rate limit and before the body is validated (a body that is not JSON still
  gets the parser's 400 or 415 first, as on every endpoint); `accounts.services.signup()` refuses
  too. `PULSE_SIGNUP=open` lets anyone create an organization again: the operator's
  choice, never the default (_What is still open_). Any other value stops the
  processes at start (pulse.E024).
- `POST /password-reset` and `POST /password-reset/confirm`, only while mail is
  on (404 otherwise): the first mails a link to an account's own address and
  answers the same 202 for every email; the second sets a password with that
  link's token (section 8).
- Login opens a session of 30 days and returns an access token, a JWT (HS256,
  signed with `PULSE_JWT_SECRET`, valid for `PULSE_JWT_TTL_SECONDS`, 15 minutes by
  default), and a refresh token. `accounts.authentication.JWTAuthentication` reads
  the access token from `Authorization: Bearer <token>`.
- **A login with a second factor** ([ADR 0056](docs/adr/0056-mfa.md)): for an
  account that has one, the right password answers 401 `mfa_code_required` with a
  challenge, and only `POST /login/mfa` with it and a code answers tokens. The
  challenge is 256 random bits, kept in Redis under its sha256 for 5 minutes with
  an HMAC of the password hash (`DJANGO_SECRET_KEY`) and the factor's id, and
  works once: a password changed, or the factor removed or replaced, between the
  steps makes it dead
  (`mfa_challenge_expired`). It is issued only after the right password, so it
  tells nothing a right password does not. Wrong codes are counted per account
  for the hour across every route (section 4); the challenge survives a wrong code
  until it expires. A recovery proof sent at the first step is spent by the
  second.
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
  logged with an email. This answer and that of `GET /me/sessions` carry
  `Cache-Control: no-store`, so no cache keeps the devices and addresses.
- A person has at most 10 open sessions: the 11th login ends the one unused
  longest, logged at INFO with the user id and session id, so forgotten logins do
  not pile up. A session used within one access token's lifetime is spared, up to
  20 open sessions: its access token may still be in use, and someone else's
  login must not cut it off mid-work. Logins of one person take turns on a lock of their row, taken only
  after the password is checked: nobody without it can make anyone wait. Ended
  sessions and their refresh tokens are deleted 30 days after they end.
- A stolen token, or a leaked `PULSE_JWT_SECRET`: _8. Using a stolen token_.
- **A script uses an API key, not a person's login** (since 2026-12-10,
  [ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)). The owner and admins
  make one with `POST /t/<slug>/api-keys/`; it is sent as a token is,
  `Authorization: Bearer pulse_key_...`, and never read from a query string or a
  body. `apikeys.authentication.APIKeyAuthentication` is asked before the JWT
  class and answers only for a value that starts with `pulse_key_`. A key works
  under `/t/<slug>/` only, in the organization whose schema holds it; anywhere
  else it is a 401 before any query. A key that is unknown, revoked, expired,
  mistyped or another organization's answers exactly as a bad token does: the
  same 401, body and `WWW-Authenticate` (`tests/orgs/test_response_contract.py`),
  so none can be told from another. A revoked key answers 401 from its next
  request, in every process: each request looks the key up
  (`tests/apikeys/test_key_races.py` revokes it on another connection).
- **`/ready/pipeline` tells anyone only `ok` or `degraded`** (ADR 0058): no signal,
  host, organization, count, reason or time. Which signal failed is shown only to
  `Authorization: Bearer <PULSE_METRICS_TOKEN>`, compared in constant time; a missing,
  malformed or wrong token gets the same status, body and headers as none (no 401,
  so nothing tells a guess apart), and every answer is `Cache-Control: no-store`, so
  no proxy hands a detailed answer to someone else. Each API process computes it at
  most every 10 s whoever calls, so a flood costs a cache read
  (`tests/core/test_pipeline.py`). No value an organization can write moves a
  signal: a shorter interval makes a monitor due now at the earliest, never in the
  past, and `checking` reads the worker's record of the check tasks it ends, never
  monitors' freshness, so neither slow targets nor a shorter interval let a member
  turn every installation's answer `degraded` (`tests/monitors/test_progress.py`).
  `delivering` counts only failures no organization produces (the relay before it has
  the recipient, Slack, or receivers unreachable in 3 organizations) and an expired
  lease only to email and Slack, so a member's own receivers answering 500, refusing
  connections or trickling their answer, and a relay refusing a member's address, never
  fail it (`tests/core/test_pipeline_delivering.py`,
  `tests/notifications/test_channels.py`). Each
  organization is read in a transaction of its own, so no lock outlives its visit.
- **A deleted organization is an unknown slug** (since 2026-12-15,
  [ADR 0061](docs/adr/0061-deleted-organizations.md)): every request under its
  slug, with a token, a key or nothing, answers the unknown slug's 404, from the
  deletion's commit and in every process, though each keeps its slug cache. A 401,
  405 or 429 there is turned into that 404 by `core/exception_handler.py`, which
  reads the organization by its schema and never the request's user; a refused
  CSRF token and the redirect to a path with its slash, both Django's, likewise
  (`core.views.csrf_failure`, `orgs/middleware.py`).
  `tests/orgs/test_deleted_organization_requests.py` compares each answer with
  `/t/nosuch/`'s, byte for byte.
- **Through the API, only its owner learns a deleted organization can be restored** (since
  2026-12-17, ADR 0061, Part 3): `POST /me/organizations/<slug>/restore` answers
  the same 404, body and all, for a slug that does not exist, an active
  organization, one past its `purge_after`, and anyone it does not name as owner;
  only the owner then gets a second factor's or a password's 403
  (`tests/orgs/test_organization_restore.py`). A malformed slug is refused before
  any query, as the routing middleware does.
- `IsAuthenticated` is the default for every view. A view is public only by
  subclassing `core.views.PublicAPIView`: `/health`, `/ready` (since D9),
  `/ready/pipeline`, `/t/<slug>/status`, `/signup`, `/login`, `/token/refresh` (the refresh token is
  its credential). `/t/<slug>/status/live` is a plain Django view, public too, and
  so are the API's docs, `/schema` and `/docs` (_The API documentation_ below).
- A missing, malformed, expired or forged token, one whose session ended, or one
  whose account was deleted, answers 401 with `WWW-Authenticate: Bearer`.
- An unknown email and a wrong password get the same 401 and the same body, and
  take about the same time: Django hashes a password even when the email is
  unknown. A wrong password on an existing account also writes its `login_failed`
  event, about 2 ms more (measured from outside on the runtime image: 43.8 ms against
  41.6 ms, medians of 48 runs each).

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
user has would leak it. Since the Tenancy task they are unique per organization (below).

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

**The tests.** The fix above was for one user against another; organizations and roles
(both below) have since replaced the owner filter. What holds the property today:

- An outsider at another organization's URLs: 404, the same as for an unknown slug, on
  every route and method (`test_every_tenant_route_and_method_follows_the_contract`).
- A member of one organization, at their own organization's URLs, with the ids of
  another's rows: on every route whose path takes an id, the 404 an id nobody has gets,
  and none of the other organization's rows changed
  (`test_an_id_of_another_organization_is_not_found_in_ones_own`). An id behind another,
  as a team member's, is also tried behind one's own.
- The same member with another organization's id, or the email of a member of it, in a
  query or a body: the answer one nobody has gets
  (`test_an_id_of_another_organization_in_a_query_or_a_body_is_nobodys`). An invite's
  email and an email destination's `to` may be anyone's: both are accepted, with the same
  answer. Whether an invite's email has an account at all is
  `test_the_answer_is_the_same_whether_or_not_the_email_has_an_account`
  (`tests/orgs/test_invites.py`). The fields come from the OpenAPI schema: one that Pulse
  reads and the schema leaves out is not tried.
- A new route or field fails these until it has a case, or the field is listed, for that
  route, as naming no row. The three are in `tests/orgs/test_every_route.py`.
- Inside one organization every member reads every monitor, on purpose, and a change
  outside the caller's roles is a 403 that changes nothing
  (`tests/monitors/test_monitors_of_another_team.py`, which fails for a new
  `/monitors/<id>/...` route until it is covered).

The public status page is the deliberate exception: it shows the monitors of every
member of the organization, but only those with `is_public` set (default off), and nothing about the
others is read. `tests/monitors/test_status_page.py`. For each one it shows its name,
`state`, `stale`, uptime, p95, coverage (`coverage_percent`, `unobserved_minutes`:
how much of 90 days Pulse's checks stand for) and its latest incidents, and, while the monitor is
`unknown` or `stale`, `not_checked_since`: when Pulse last had a result for it. That
tells the public when Pulse itself stopped checking a public monitor, on purpose
(the truthful status, [ADR 0047](docs/adr/0047-truthful-status.md)); nothing about
a private monitor, its state included, is read for the page. Nor does anything that
happens to a private monitor make the page again: `generated_at` would tell when. Of a
public monitor, its incidents do, its creation, deletion and restoration, and a change of
its name, visibility, interval or maintenance window (any change of the window, its end
included); a change of its URL, contact or thresholds does not.

**Since organizations (the Tenancy task).** The same attack across organizations finds
nothing to read: each organization's monitors are in its own Postgres schema, and
a request under `/t/<slug>/` runs in that schema only. A valid token that is not
a member of the organization gets 404 before any monitor is looked up, the same
as an unknown slug, headers included: the `Deprecation`, `Sunset` and `Link`
headers of a deprecated operation go on answers below 400 only
(`tests/core/test_deprecation.py`). Inside one organization the filter above is by the caller's
membership (`assignee_id`) instead of `owner_id`, and names are unique in the
organization: a 409 tells a member that a colleague uses a name, and nothing
outside it. `tests/orgs/test_tenancy.py`, `tests/monitors/test_monitors_of_another_team.py`,
[ADR 0026](docs/adr/0026-schema-per-tenant.md).

**Since teams (2026-12-02).** The assignee is renamed the monitor's contact
(`contact_id`); the filter above was by it until roles (below). Teams are not
filtered: every member of an organization reads every team of it,
`GET /t/<slug>/teams/` and `/t/<slug>/teams/<id>/`, which name everyone in a team
by membership id and email. So a member learns the email of every colleague in a
team, and that colleague's team and role in it; a separate organization is the
wall, as for monitors. Another organization's teams are in its schema, out of
reach: the tenancy test calls both routes as a member of another organization and
as a person in none, who get the 404 of an unknown slug and see no team name or
email of the other organization. A team member whose membership is not one of this
organization's, which only a write that skips the services could store, is shown
without an email (`tests/teams/test_reading_teams.py`).

**Background work.** A task runs in the schema its message names. A message that
names a schema no organization has (written into Redis by someone who can reach
it, or left from an organization that is gone) fails before the task runs, and is
logged at ERROR with the task and the schema, where the library alone would run
it in `public`, and there the tick and the roll-up visit every organization. Work
registered to run after a commit runs in the schema it was registered in, not
wherever the connection is at commit (`orgs.tenancy.on_commit`; ruff bans
`transaction.on_commit` and `connection.on_commit` elsewhere). A callback that raises is
logged, never raised into the request (ADR 0062): the line names the callback (or its
type, never its repr) and the exception's type, and its traceback holds the exception's
message. Today every callback's exception is a library's connection error (a host and
port, never a password); a callback whose exception could carry a URL, an address or a
secret catches it itself and logs the type only, as sending a delivery does. `tests/orgs/test_task_schemas.py`, `tests/orgs/test_after_commit.py`.

**No tenant table in `public`** (since 2026-12-17, [ADR 0059](docs/adr/0059-purge.md),
Part 3). Postgres skips a schema of `search_path` that does not exist, so a statement
still running in a dropped organization's schema would read and write `public`'s
table of the same name. What is checked, and when: each start of the API, the
worker and beat refuses while `public` holds a table, view or other relation named
as one of a tenant app's (`pulse.E042`); the purge and the drop of an unclaimed
organization read it again right before each `DROP SCHEMA` and drop nothing while
one is there (Part 4, `orgs.purge.drop_schema`), and so does
`make restore-tenant-undo`, in its own SQL, for the tables the restored schema
holds. Between those, a relation someone creates in `public` is not seen until
the next start or drop.
A start that cannot reach the database warns (`pulse.W005`) and goes on: nothing is
served from a database that does not answer. `tests/orgs/test_public_tables_check.py`,
`tests/orgs/test_organization_purge.py`; the real processes in
`tests/test_start_checks.py`.

**A request or task in a dropped schema fails closed** (ADR 0059, Part 4). With no
tenant table in `public`, its next statement fails with "relation does not exist";
the tenant middleware then reads, in `public`, whether its organization is still
active and its schema still there, and answers the unknown slug's 404 when not (a
WARNING with the public id); `OrganizationTask` stops the task the same way, with
no retry. A missing table in a live schema stays a 500. `migrate_all` holds an
advisory lock per organization while it migrates it; the purge leaves a locked
one to the next night and the drop of an unclaimed organization refuses it (both
through `orgs.purge.drop_schema`, which also reads `public` for tenant tables), and
`make restore-tenant-undo` tries the same lock and refuses too (backup.py cannot
import `orgs`: `tests/orgs/test_backup_locks.py` holds the two to the same lock and
the same tables), so no `migrate_all` migration runs in a schema dropped under it.
A plain
`manage.py migrate` or `migrate_schemas` (django-tenants' commands, which Pulse's
runbooks use only with every process stopped) takes no such lock: run while the
purge or an unclaimed drop drops the schema it migrates, its next statement could
create a tenant table in `public`; the next drop and the next start refuse while it is there
(`pulse.E042`), so the cost is downtime and its removal, not another organization's
rows (ADR 0059 Part 4, Known limits). `tests/orgs/test_organization_purge_races.py`
(two real connections each).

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
`permission_classes = []` (the test checks itself against such a route). A member
of a deleted organization is no member: the membership join reads only active
organizations, `GET /me/organizations` leaves it out, and its invitations are
refused as unknown ones ([ADR 0061](docs/adr/0061-deleted-organizations.md)). Errors
are JSON, never Django's HTML pages, except with `DEBUG` on: an unknown path, a
refused request and an unhandled error then get Django's debug pages. An unknown
slug is JSON either way.

**Since roles (2026-12-02): who may do what inside an organization.** Decided by
the project owner (the two scopes of roles on 2026-12-01, the rest on 2026-12-02)
in [ADR 0034](docs/adr/0034-teams.md), [ADR 0035](docs/adr/0035-roles-in-two-scopes.md) and
[ADR 0036](docs/adr/0036-visibility-inside-an-organization.md). "A member reaches
only the monitors assigned to them" is replaced by two kinds of role: an
organization role (owner, admin, member; one owner, `uq_membership_one_owner`) and
a role in each team (lead, member).

Who reads what: **every member reads everything in the organization**, its teams
and their rosters (membership id, email, role) and every monitor with its URL,
assertions, checks, uptime and incidents. Every read goes through one function,
`monitors.services._monitors(caller)`, so a per-team "members only" switch can be
added later; it is not built. The organization stays the wall: another
organization's rows are in another schema, and its ids answer 404 as before. A
client whose staff must log in gets an organization of its own, never a team in
the company's.

Because every member reads every URL:

- Built first, so that no credential was in a URL when every member could read
  it: a monitor URL with a user name or password (`https://user:password@host/`)
  is refused, and the release that brought the rule migrated nothing while one
  was left (_Secrets_, _In a monitor's URL_). A token in a query string cannot be
  told from an ordinary parameter, so it is warned against, not refused.
- Every credential field added later (headers, passwords for authenticated
  checks) is write-only: never returned (a `"set": true` marker instead), kept
  when an update sends `null`, never logged or sent in an alert, encrypted at
  rest, and no role can reveal it.

Who may change what (the whole table, one row per action, is `orgs/policy.py`):

| Who | May change |
| --- | ---------- |
| The owner, an admin | every monitor, in every team and in none; the teams: creating, renaming and deleting them, moving a monitor into one or to organization level, making and unmaking leads, putting anyone in a team or taking them out; the organization's people: the member list, inviting members and revoking their invites. The owner alone invites an admin, revokes an admin's invite, promotes and demotes, and transfers ownership to another admin, each but revoking with a password typed in the last 5 minutes; a transfer revokes the former owner's pending admin invites in its transaction. Deleting the organization joins these when built |
| A team's lead | the team's monitors: as its members, and also deleting one and restoring a deleted one, making one public or private, renaming a public one, opening an incident by hand on a public one, setting or clearing one's contact (any active member, by id or email), naming anyone as the contact of one they create; renaming the team, putting members in it by email and taking members out |
| A team's member | the team's monitors: create (with themselves as contact, or none named), change (every field but `is_public`, and the name while public), check now, open an incident by hand on one that is not public |
| A member in no team | nothing but stepping down as a monitor's contact: in effect a viewer |

A monitor's contact, whatever their role, may step down (`DELETE
/t/<slug>/monitors/<id>/contact/`); that needs a membership, so an API key never
steps down. The contact gives no other right.

A monitor in no team is the organization's: only the owner and admins change it.
Anyone in a team may leave it; nobody else's place changes without the role
above.

**What I tried.** In acme, an owner, an admin, a lead and a member of ERP, a lead
of Payroll and a member in no team, against a monitor of ERP and one in no team,
public and private: every use of every route that changes something.

**What happened before.** Nothing to try: every membership was an owner, and a
member reached only the monitors whose contact they were.

**The fix.** Every service that changes a monitor takes the caller (an `Actor`)
and checks its own action against the caller's roles on the monitor's team
before writing: `create_monitor`, `update_monitor`, `delete_monitor`,
`check_monitor_now`, `open_incident_by_hand`, `move_monitor`, `set_contact` and
`clear_contact` (which lets the contact step down without the action); so do the team
services, `create_team` and `change_team`, and `delete_team`,
`add_team_member`, `change_team_member` and `remove_team_member`, which take the
caller's membership, check the action before any lock, and check it again on the
membership read under the organization's row lock, as the changes to people do. The action is bound to the operation inside the service, so a view can neither skip the check nor name the
wrong action. A refused change on a monitor the caller can read is 403
`{"detail": "Your role does not allow this.", "code": "role_not_allowed"}`, after
the 404 of a monitor or a team that is not there and the 400 of an invalid body.
A team action asked without its team falls back to the organization role, so the
mistake refuses rather than allows. Roles are read from the database on every
request, the team roles once per request and only when a member's change needs
them: a demoted lead loses the lead's powers from their next request. Changing,
deleting, moving and opening an incident by hand re-read the monitor's team, name
and `is_public` under a row lock, so a change committed meanwhile (a lead
publishing it) is the one judged.

**The tests.** `tests/orgs/test_policy.py` writes the role table out a second
time and checks each cell. `tests/orgs/test_route_actions.py` calls each use of
each changing route as the six callers above, on a team's monitor and on one in
no team, public and private, against that table; a route that changes something
and has no use there fails it, and so does a delete checked as a change. The
tenancy test, `tests/orgs/test_every_route.py`, gains a fourth caller, a member
of the organization in no team, who gets 403 `role_not_allowed` on every `POST`,
`PUT`, `PATCH` and `DELETE` of every route under `/t/<slug>/`, except a written
list (stepping down as the contact of the monitor in the test's paths, whose
contact that member is; personal destinations join it with their routes; a member
in no team has no place in a team to leave): a route added without any check fails
it. With the check of check-now removed, 8 tests of the suite fail,
in four files; with `DELETE` checked as a change, 2.

Text on the public page. Only a lead or above makes a monitor public, renames a
public one or opens an incident by hand on one, and the page lists only the
incidents opened since a monitor was last made public (`monitors.public_since`),
so a cause a team member typed while it was private never reaches the page when
it is published. A latency incident's cause, written by Pulse, publishes the
threshold and where it comes from ("3 checks in a row slower than 800 ms (team
default)"), as decided (ADR 0038): a threshold is no secret, and visitors learn
why the page says `degraded`. For a fault that comes and goes, the cause of either
kind also says how often: "9 of the last 17 checks failed", "9 of the last 17
answers slower than 800 ms (monitor)" (ADR 0004). The page's uptime shows
failures already; how often a monitor is slow is new there, and no secret. An
incident opened by hand locks the monitor first, so a lead publishing it at the same
moment waits, and the incident is older than `public_since`; published first, the
team member is refused.
`tests/monitors/test_public_since.py`, on two connections.

Maintenance as a way to silence a monitor. A `maintenance_until` years ahead
switches the monitor's incidents off as surely as deleting it. A team member sets
it at most 24 hours after the window's start, `maintenance_started_at`, which a
change of the end keeps, so moving the end forward every day stops there (403
`role_not_allowed`); a lead or above further; nobody more than 92 days ahead
(400), which also catches a mistyped year. `tests/monitors/test_maintenance_limits.py`,
and the per-role test with 2 hours, 3 days and 100 days. The 24-hour limit stops
mistakes, not a member set on silencing a monitor: the role also lets them end
the window and open another, or change its URL, its interval or its expected
status. What makes such a silence visible: a public monitor shows `maintenance`
on the status page while its window lasts, and members list the monitors in a
window with `?in_maintenance=true` (ADR 0038,
`tests/monitors/test_latency_incidents.py`); and every change writes an audit
entry (who, with which role, the window's start, the old end, the new end) in the
organization's schema ([ADR 0044](docs/adr/0044-audit-log.md),
`tests/audit/test_monitor_actions.py`).
Built too: checks run during maintenance are stored, marked as such, and
left out of uptime with `maintenance_percent` shown next to it, so a long window
cannot quietly raise the figure, and a check made while an availability incident
opened before the window is open is not marked, so a window set during an outage
does not hide the rest of it
([ADR 0037](docs/adr/0037-check-outcomes-and-expected-status.md), amended
2026-12-02).

**Since invites (2026-12-03): joining an organization.**
[ADR 0040](docs/adr/0040-invites-without-email.md). Pulse sends no email: the
owner or an admin makes an invite for one email and a role, gets a token once, and
hands it over; the invitee signs up with it or, with an account, logs in and
accepts it.

- Who may invite whom, from `orgs/policy.py`: a member, the owner and admins; an
  admin, the owner alone, with a recent password. A lead is a member of the
  organization and may not; a member in no team neither. The invite's role is
  never `owner` (`ck_invite_role`).
- The token: 32 random bytes from `secrets`, 43 URL-safe characters, shown in
  the answer that makes it only (`Cache-Control: no-store`), stored as its
  sha256 (`uq_invite_token_hash`), sent in request bodies only, never in a URL,
  so it is in no access log. It is in no log line, error or list:
  `tests/orgs/test_invites.py` and `tests/orgs/test_joining.py` read every
  captured log record for it and for its hash.
- Expiry and reuse: it works 7 days and once. Using it locks the organization's
  row, then reads the invite again: of two accepts at the same moment on two
  connections, one joins and the other gets the 400
  (`tests/orgs/test_invite_race.py`). A revoked invite stops at once; a demoted
  admin's pending invites are revoked with the demotion. Whoever is removed, leaves or
  is deactivated does not come back with a second invite that was pending: the end of
  the membership revokes those to their email too (`tests/orgs/test_departures.py`).
- Enumeration: making an invite answers the same, headers included, whether or
  not the email has an account; a 409 comes only for an active member of this
  organization, whom the inviter can list anyway. A token that is unknown, used,
  revoked, expired or for another email answers one 400, the same bytes, at
  sign-up and at accept. At sign-up a working token for an email that has an
  account answers sign-up's 409, so the inviter, who holds the token, can learn
  it; anyone can at plain `POST /signup` where sign-up is open (_What is still
  open_).
- The member list and the pending invites answer `Cache-Control: no-store`: no
  browser cache keeps their emails.
- **Since invites by email (2026-12-14, [ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)).**
  With mail on, nobody but the invitee ever holds the token: the create answer's
  `token` is null, and the mail task makes the token under the organization's
  lock, stores its sha256 and mails `<PULSE_PUBLIC_URL>/invites/accept#token=...`
  to the invite's stored address only. The token is in no task message (ids and a
  round only), no log line, audit entry or `outgoing_mail` row
  (`tests/orgs/test_invite_mail.py`, `tests/audit/test_no_secrets.py`). A
  permanent refusal or spent retries clear the hash, so no unmailed token works. A
  resend (`POST /t/<slug>/invites/<id>/resend/`, whoever may make an invite of its
  role, an admin's with a recent password, API keys never) clears the hash and
  moves the round under the organization's lock: the token mailed before stops at
  once, and a task of an earlier round writes nothing
  (`tests/orgs/test_invite_resend_race.py`). Resends are counted per invite, 3 in
  a clock hour, in Redis inside `fail_closed` (503 when it cannot count); a
  refused caller spends none. The task runs in the invite's organization's schema
  and stops for an invite of another organization. With the token gone from the
  inviter, the sign-up 409 above no longer tells the inviter anything.
- What the invitee gets: the invite's role, in no team, so a new member reads
  everything and changes nothing until a lead or an admin adds them to a team.
  Their other organizations are untouched.

Given away, on purpose: every member reads every monitor's URL and assertions and
every roster; a refused change confirms, inside the organization only, that a
monitor exists; a monitor's `contact` (the assignee, renamed) is the person to
ask and grants nothing. A team's lead adds people by email and so learns whether
an email belongs to a member of the organization, as the owner and admins can
from the member list; setting a monitor's contact by email (`PUT
/t/<slug>/monitors/<id>/contact/`) tells a lead the same. Nobody else can: there and
on `POST /t/<slug>/teams/<id>/members/` a caller who may not act gets the role's
403 before the email is looked up, so the
400 for an email no active member has, the same for an email with no account and
another organization's member's, reaches only those allowed to add
(`tests/teams/test_team_members.py`, ADR 0036).

A lead does not learn more than that. Setting a contact by membership id answers
with that member's email, so a lead stepping through ids would read the member
list. Naming someone else by id therefore takes the owner's or an admin's role
(`NAME_CONTACT_BY_ID`), on `PUT .../contact/` and on `POST /t/<slug>/monitors/`.
A lead whose organization role is member names others by email, and by id only
themselves or `null`. Any other id gets the role's 403 before it is looked up, so a
made-up id and a member's id answer alike
(`tests/monitors/test_monitor_contact.py`, ADR 0036, amendment 2026-12-10).

**Since API keys (2026-12-10): what a key may do.**
[ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md). A key holds one role, of
the organization (`admin` or `member`) or of one team (`lead` or `member`), and
goes through the same role table as a person (`orgs.policy.Actor.of_key`).

- It is allowed at most what a person with the same roles is: `allows()` refuses
  to a key every action of `KEY_NEVER` before it reads any role, and `require()`
  answers 403 `key_not_allowed` for them, even to an `admin` key. `KEY_NEVER` is
  the organization's people (the member list, invites, roles, the people of
  teams, naming a monitor's contact by membership id), managing keys, transferring
  ownership, and every action that asks for a recent password, since a key has
  none. A lead key may still name a contact by email, as a lead may. A leaked key cannot make another key or a member, and so cannot
  widen its own access or outlive its revocation.
- A team key acts only in its team; another team's monitors answer it 403
  `role_not_allowed`, as they would a person. An organization `member` key reads
  everything and changes nothing.
- A key of another organization is unknown here (401): keys live in their
  organization's schema, so there is nothing to find.
- Only the owner and admins make, list and revoke keys, and their 403 comes before
  the body and the id: whether a key or a team id exists is theirs to learn. At
  most 50 keys not revoked per organization (409 `limit_reached`).
- A team with keys neither revoked nor expired is not deleted (409): a pipeline
  never stops because a team was deleted without anyone choosing it.

`tests/orgs/test_policy.py` checks each cell of the table for five kinds of key;
`tests/orgs/test_route_actions.py` calls every route that changes something with
them; `tests/orgs/test_every_route.py` calls every route with another
organization's `admin` key and gets 401; `tests/apikeys/test_keys_through_the_api.py`
holds the ticket's examples.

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

**The fix.** `core/ssrf.py`, behind the one outbound path `core/outbound.py`
(every request to a URL a customer gave goes through `judged_request`, which
judges the host with the caller's allow list and connects to that address through
the shared `client()`), used in two places:

- **On create and edit:** the serializer answers 400.
- **On every check:** `probe` records the result `blocked` and sends nothing. DNS
  can change after a monitor is created.

How it decides:

1. The host is resolved with `socket.getaddrinfo`. Spellings such as `127.1`,
   `0x7f.0.0.1` and `2130706433` all come out as `127.0.0.1`; the URL text is
   never inspected.
   A URL whose host cannot be read, a malformed `xn--` name included, is a 400; one
   already saved is a failed check (`error`), and an alert to one an attempt that
   failed with `name_not_resolved`.
2. Every address is judged. It is forbidden if it is private, loopback,
   link-local, reserved or multicast (the ticket's five), not globally routable, or
   one Python counts as public and is not: the old site-local range `fec0::/10`,
   and clouds' own services, `168.63.129.16` (Azure), `161.26.0.0/16` and
   `166.8.0.0/14` (IBM Cloud), `199.36.153.4/30`, `199.36.153.8/30`,
   `2600:2d00:2:1000::/56` and `2600:2d00:2:2000::/56` (Google Cloud). An IPv4 address written as IPv6 (`::ffff:…`) is
   judged as the IPv4 one.
3. If any address is forbidden, the host is refused, unless its name is in
   `PULSE_ALLOWED_PRIVATE_HOSTS` (in development `flaky,shop`, and since D9 `api`,
   so Pulse can monitor its own `/ready`; empty in `.env.production.example`, since
   every organization shares the list). That list comes from the environment;
   nothing in the API can add to it. It opens private addresses only
   (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `fc00::/7`),
   and of those neither the addresses clouds document as their own (metadata, DNS,
   time) nor Pulse's Postgres and Redis, which are refused by name, with an empty
   list and on a public address too, and by address. Loopback, link-local and every other
   address of 2 stay refused whatever is listed
   ([ADR 0071](docs/adr/0071-addresses-no-allow-list-opens.md);
   `tests/monitors/test_ssrf.py`, `tests/core/test_own_services.py`).
4. The check connects to the address that was judged, not to the name, so a
   second DNS answer cannot differ from the first (DNS rebinding). The name still
   goes in the `Host` header and the TLS handshake. An international name has one
   spelling in all of these and in the allow list, the encoded one the request
   sends: Python would look `straße.example` up as `strasse.example`, another
   domain, and accept its certificate.
5. Redirects are not followed.
6. Cookies are never stored or sent. Checks connect to an address (4). A cookie kept
   from one site could go to any other site on that address.
7. A check reads at most 1 MiB of the answer, decompressed, and stops once 2 MiB
   have come that decompress to less: a target that answers with gigabytes, or
   with a small gzip that expands to them, cannot make the worker or an api process
   hold more ([ADR 0010](docs/adr/0010-check-deadline.md), amended 2026-12-14).

The gaps in the five properties, measured on Python 3.14:

| Address | Any of the five? | `is_global` | Without the extra rule |
| ------- | ---------------- | ----------- | ---------------------- |
| `100.100.100.200` (a cloud metadata service, in `100.64.0.0/10`) | no | no | allowed by the five alone |
| `224.0.0.1` (multicast) | yes | yes | allowed by `is_global` alone |
| `64:ff9b::7f00:1` (NAT64 form of `127.0.0.1`) | yes | yes | allowed by `is_global` alone |
| `fec0::1` (site-local, before `fd00::/8` replaced it) | no | yes | allowed by all of them |
| `168.63.129.16` (Azure's DNS, health probes and VM agent) | no | yes | allowed by all of them |
| `161.26.0.10` (IBM Cloud's DNS), `166.8.0.0/14` (its service endpoints) | no | yes | allowed by all of them |
| `199.36.153.8` (Google Cloud's APIs, from inside its network) | no | yes | allowed by all of them |

After:

```
{"url":["This host is on a private or internal address, which Pulse does not check."]} <- http://postgres:5432/ -> 400
... the same 400 for redis:6379, 169.254.169.254, localhost:8000, localhost:9999, 127.1, 2130706433, [::1]:8000
http://flaky:8000/   -> {"ok":true,"status_code":200,"latency_ms":2,"error_type":null}
https://example.com/ -> {"ok":true,"status_code":200,"latency_ms":79,"error_type":null}
```

**Mail is not a way in.** Pulse sends mail to one place: the relay in
`PULSE_EMAIL_HOST`, the operator's configuration, which no API call can change.
A customer chooses a recipient (later: email destinations, invites), never where
Pulse connects, so the SSRF guard does not judge the relay. A recipient is one
plain address and no value passed in can add a header (a line break or other
control character becomes a space; Bcc, From and the rest of Pulse's own are
refused), so a monitor's name in a subject cannot add a recipient
(`tests/core/test_mail.py`).

**Alert destinations.** A webhook or Slack destination's URL is judged by the
same guard when it is made and whenever it changes, against its own allow list,
`PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` (`catcher` in development, empty in
production), never monitors' list: a host a monitor may check is not thereby one
that may receive an organization's alerts. What no list opens (3, above) is the same
for both. A URL with a user or password, another
scheme, or over 2048 characters is refused before any lookup; a Slack URL must
start with `PULSE_SLACK_WEBHOOK_BASE`. `tests/notifications/test_destinations.py`:
`postgres`, loopback, link-local, `10.0.0.1`, `[::1]`, `api` (on monitors' list),
another scheme, a user and password and a name that does not resolve are refused
on create and on change; `catcher` passes only through the destination list.

**How long the lookup may take.** During a request it ends after 2 seconds, Postgres's and
Redis's for a listed private host included, takes one of
the places of slow requests after half a second, and counts against the organization's
time (`core/lookups.py`, `tests/core/test_lookups.py`;
[ADR 0015](docs/adr/0015-ssrf-guard.md), amended 2026-12-26).

**Testing a destination** ([ADR 0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md))
is the one outbound request an owner or admin can ask for at will. It is sent by the
`deliveries` worker, never in the request, through the same strategy as a delivery,
so everything below holds for it. A test asked for is bounded per destination: one a
clock minute and ten a clock hour, counted in Redis under keys that carry the schema
(one organization's tests never count against another's destination with the same
id), with Redis down a `503`. The test at a destination's creation is not counted,
and an organization may make any number of destinations, so an owner or admin can
have Pulse post the fixed test body to any public host, or mail any address a
subject and body holding a destination name of theirs (100 characters), once per
destination made. That is bounded by the API's throttle per address
(`PULSE_RATE_LIMIT_PER_MINUTE`) and, for mail, the organization's `emails_per_hour`;
it reaches no further than an alert to that destination would, and no other
organization or member gains anything. What a test writes on the destination is a
code or a status, never the receiver's body or a relay's words
(`tests/notifications/test_ping.py`).

**Sending to a destination** ([ADR 0054](docs/adr/0054-delivery-per-destination.md))
goes through `core.outbound` only: `judged_request` with `outbound.client()` (no
redirects, proxies or cookies) and the destination allow list, so the address is
judged again at every attempt, and the request goes to the judged address with
the name in `Host` and SNI. An address judged private now ends the delivery
`failed` (`blocked_address`) with nothing sent; a redirect is never followed and
ends it (`redirect_refused`); the answer's body is never read. Attempts run in the
`deliveries` container, which is not on `pulse-targets`. The URL and the secret are
unsealed in that worker for one attempt and never logged or stored elsewhere:
deliveries and attempts keep codes and the shown host only. Credentials no key
opens (a restore under another `PULSE_SECRETS_KEY`) end the delivery `failed`
(`cannot_decrypt`) at once: nothing sent, nothing retried. No answer can leave a
delivery `sending`: a `Retry-After` Pulse cannot read is ignored, and a fault while
sending ends it `failed` (`send_failed`), unless it is a database error
(`OperationalError`, as when Postgres goes away), after which it is tried again. The log
line of either names the exception's type and never its text. A Slack message is its one line with `&`, `<` and `>`
escaped, so a monitor's name cannot mention `<!channel>` or hide a link, and with
each dot inside a word (full-width and ideographic full stops included) and each
`://` replaced by a look-alike, so Slack links no
bare URL or domain either (`tests/notifications/test_channels.py`); only up to 64
bytes of a Slack refusal are read, decompressed, and kept only when they are one
lowercase word (`tests/notifications/test_receiver_answers.py`: 64 MiB answered
to a webhook or Slack, plain or gzip, and the attempt holds under 1 MiB).
A mail goes through `core.mail.send` like any other (one address, no header a
value can add, the mail limits), and its error keeps the relay's words with every
address replaced, the recipient's ASCII form included (`tests/core/test_mail_smtp.py`).
`tests/notifications/test_deliveries.py`: the judged address with the name in
`Host` and SNI, a name that now resolves to a private address, a redirect,
credentials no key opens, a `Retry-After` of Unicode digits or too long, a send
that raises, and no URL or body in a reason or log line.

**The test.** `tests/monitors/test_ssrf.py`: monitors for `postgres:5432`,
`redis:6379`, `169.254.169.254` and `127.0.0.1` are rejected, the allow-listed
targets are created and checked, a host that turns internal after creation is not
called, the connection goes to the judged address after exactly one lookup, and a
302 to `127.0.0.1` is not followed. Every other test runs with a fake resolver, so
none depends on real DNS. `tests/core/test_outbound.py`: of two sites on one
address, the second is not sent the first one's cookie; one lookup, then the judged
address with the name in `Host` and SNI; no redirect, no proxy variable; 64 MiB
sent as fast as loopback goes, plain or gzip, held under 4 MiB (and
`tests/monitors/test_checks.py` through a check);
`tests/core/test_imports.py`: the guard and the transport import no Pulse app.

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
  every request. Believing it is safe only when nothing but the proxy reaches the
  api: `compose.yaml` publishes it on the host's loopback (`127.0.0.1:8100`), which
  holds only on Docker Engine 28.3.3 or later, and nothing but the proxy may join
  Pulse's networks (docs/DEPLOY.md, _TLS in front of Pulse_).
- `/health`, `/ready`, `/ready/pipeline` and `/t/<slug>/status` are not limited.
- What one request's body costs is limited too: 64 KiB, in UTF-8 only, at most 100
  levels deep ([ADR 0028](docs/adr/0028-api-documentation.md)). Some charsets take a
  time that grows with the square of the size, and making text of a nested value one
  that grows with the square of its depth.
- `/password-reset` (only while mail is on) counts the address against
  `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` in a scope of its own, then the email, 3 an
  hour, known or not (an HMAC of the email names the counter, as for wrong
  passwords). Over either, the answer is still 202 and no mail goes: a different
  answer would tell whether the email was asked about. `/password-reset/confirm`
  has its own per-address limit of the same number, since each valid link costs a
  password hash. With Redis down both answer 503 with `Retry-After: 5` instead of
  the 500 the other routes give ([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)).
- A second factor's codes ([ADR 0056](docs/adr/0056-mfa.md)) are counted per
  account, by every route that checks one together: `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR`,
  default 10 an hour, then 429 even for the right code until the hour ends. A right
  code gives its count back. An hour, not a minute: 10 a minute would be 14,400
  guesses a day, about a 4 % chance a day of hitting one of the three codes valid
  at a time; 10 an hour is about 0.07 %. `/me/mfa/confirm` is also limited per
  address in a scope of its own (`PULSE_AUTH_RATE_LIMIT_PER_MINUTE`). Both counts
  fail closed: 503 with `Retry-After` when Redis cannot count (`/reauth` keeps its
  address limit's 500 first). A code is accepted once: a TOTP step only after the
  last one accepted, a recovery code until it is used, each by a conditional
  `UPDATE` (`tests/accounts/test_mfa_limits.py`, `test_mfa_reauth.py`).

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
together: `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE`, default 10. Wrong passwords on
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
  no email, and a guessed email cannot be confirmed against a copy of it. The
  key's other uses are the password-reset count and a login's password mark
  (_Secrets_, _Rotating DJANGO_SECRET_KEY_).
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
Retry-After: 60
{"detail":"Request was throttled. Expected available in 60 seconds."}
nobody@example.com, eleven: 401 401 401 401 401 401 401 401 401 401 429
during the flood, the owner's phone, logged in before, confirms and ends a thief's session:
  /reauth on the phone: ['access_token', 'expires_in', 'token_type']
  phone ends the thief's session: 204
  the thief's token: 401
a second stolen session guesses with /reauth, eleven times, each from its own address:
  403 403 403 403 403 403 403 403 403 403 429
:1:rl:email:2665ed78...:29930302 = 12, ttl 58        <- bob's email, this minute
:1:rl:email:cdfd0167...:29930302 = 11, ttl 59        <- nobody's
:1:rl:reauth:4f21db03-82b4-43b6-a414-e8b93d243c7a:29930302 = 11, ttl 59   <- the second stolen session
:1:rl:reauth:4cde83f6-1025-442d-96d4-b301fc3b8955:29930302 = 0, ttl 59    <- the phone: its right password given back
the right password, later in the same minute: ['detail']           <- still 429
the next minute: ['access_token', 'expires_in', 'refresh_expires_in', 'refresh_token', 'token_type']
0 0 0 0 0 0 0 0 <- api log lines with either email, the password, a guess, three access tokens or a refresh token
```

**The test.** `tests/accounts/test_guessing_limit.py`: eleven wrong logins from
eleven addresses, the eleventh a 429, and the next minute the login works; the
right password over the limit is a 429; another case of the email is the same
count; an unknown email is limited the same and records nothing; 30 attempts at
once let exactly 10 through; the eleventh wrong `/reauth` on a session is a 429,
and neither a login flood on the email nor a thief's wrong `/reauth`s stop the
owner confirming on their own session; the key in the cache holds no email; no
log line holds an email or a password.

**Since API keys (2026-12-10): guessing a key.** A key's 32 random characters are
about 190 bits: guessing one is not a real attack, but each guess must not cost
Pulse a query.

- Its last 6 characters are a CRC32 of the rest. A value that fails it, a typo or
  a made-up key, answers 401 with no query and nothing counted.
- Anyone can compute a CRC32, so a well-formed key that matches no usable key
  (unknown, revoked, expired) counts one failure for the client address, under
  `badkey:<address>`, against `PULSE_WRONG_KEY_LIMIT_PER_MINUTE` (10, bounded 1 to
  60 at start-up). This is per address, not per email or per key: there is no
  account to name. Over it, every key from that address answers 429 with
  `Retry-After` before any lookup, until the minute ends; a working key from
  another address is not touched. The count is read with `peek` before the
  lookup and added to after it, so failures sent at once can pass 10 by the
  requests in flight; each costs one lookup by a unique index.
- The lookup is by the key's sha256, through a unique index: no secret is
  compared in Python, so its timing tells nothing.

`tests/apikeys/test_authentication.py`: a bad checksum costs no query and no call
to the rate-limit cache; ten unknown keys from one address answer 401, the
eleventh 429 with no query, a valid key from there 429 until the minute ends and
from another address 200.

### An owner kept out by a flood

**Attack.** Ten wrong passwords a minute on someone's email, from two addresses,
keep every login on it at 429, the right password too. Someone with no open
session left (a replaced laptop) cannot get in for as long as it goes on; a new
password, or emptying the counter, does not help, as the next login meets the
count again a minute later.

**What I tried.** Against `manage.py runserver` on the worktree's own Postgres and
Redis, with `PULSE_NUM_PROXIES=1` so `X-Forwarded-For` played the address: ten wrong
passwords from two addresses, then the right one from a third.

**What happened before.**

```
401 401 401 401 401 401 401 401 401 401      <- 5 from each of two addresses
the right password, a third address: 429
```

**The fix.** The operator, once they have checked through a channel known before
the request that it is the person, runs `make recovery-proof EMAIL=<email>
OPERATOR=<name>`, which prints a one-time proof. Sent as `recovery_proof` with the
email and the password to `POST /login`, it replaces the per-email count for that
one login ([ADR 0016](docs/adr/0016-rate-limiting.md), amended 2026-12-10).

- The limit of 5 a minute per address applies as always, before the proof is looked
  at, and the password must still be the right one (`tests/accounts/test_recovery.py`).
- The proof works once, for 15 minutes, for at most 3 passwords. Each attempt is
  claimed before its password is checked, in one statement that Postgres checks
  again after a lock wait, so requests sent at once cannot get more than 3
  passwords checked past the count per email; the others are ordinary logins, checked
  and counted as such (`tests/accounts/test_recovery_race.py`, on real connections).
- Any proof that is not live for that email (made up, another email's, expired,
  used, ended, used up) makes an ordinary login: the same answers, counts and
  events. Ordinary logins for the email keep their 429 before and after.
- Only the proof's sha256 is stored. A new proof ends the person's earlier one, and
  `make recovery-proof-end` ends it without a new one.
- Where each record lives: the proof's row keeps `issued_by` (the `OPERATOR`
  given), `ran_by` (the host login that ran make) and `created_at`, until the
  daily deletion 30 days after the proof's end; the person's activity shows
  `recovery_issued` and `recovery_login` for 90 days; the api log has `recovery
  proof used` with the user, proof and session ids. The command's WARNING `recovery
  proof issued` goes to the operator's terminal only: a command run with `docker
  compose exec` writes there, not to the api container's log.

After:

```
401 401 401 401 401 401 401 401 401 401
the right password, ordinary, a third address: 429
{"level": "WARNING", "logger": "accounts.recovery", "message": "recovery proof issued", "operator": "Ops Carol", "ran_by": "carol", "user_id": 1, "proof_id": 1, ...}
the right password with the proof, a fourth address: 200
['access_token', 'expires_in', 'refresh_expires_in', 'refresh_token', 'token_type']
the same proof again: 429
the right password, ordinary, after: 429
activity, newest first: recovery_login 192.0.2.4, login 192.0.2.4, recovery_issued None
0 0 0 0 <- api log lines with the proof, the access token, the refresh token, the email
```

**The test.** `tests/accounts/test_recovery.py`: during a flood the proof and the
right password get in while ordinary logins stay at 429; emptying the counter or a
new password alone do not; the proof works once, and three wrong passwords use it
up; each kind of unusable proof is an ordinary login, running the same statements
as the others; the limit per address still holds; no log line holds the proof or a
token. `tests/accounts/test_recovery_race.py`: five wrong passwords at once check
at most three past the count; two right logins at once make one recovery login;
issuing while a recovery login commits does not deadlock; two operators at once
leave one live proof. `tests/accounts/test_issue_recovery_proof.py`: the command.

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

**Since the Tenancy task.** `owner` became `assignee`, a membership, and is set from the
caller's membership in the same way; the test sends `assignee`, `assignee_id`,
`owner` and the rest. Signup ignores a `role` or a `schema_name` in the body: the
role is always `owner` and the schema is named after the new organization's id. A
`public_id` in the body is ignored too: Pulse generates it. A membership id that
reaches a service some other way is checked (`require_active_member`), because no
database constraint crosses from a tenant schema to `public`.

**Since teams (2026-12-02).** `assignee` is `contact`, set from the caller's
membership as before; the test sends `contact`, `contact_id` and the old names.
Since the contact can be set (2026-12-10), `contact_id` is read when a monitor is
created, and naming anyone but the caller needs `SET_CONTACT`, checked before the
membership is looked up; a `PATCH` still ignores it, and the test still sends it
there.
`team` in a body is not read, and `team_id` is read when a monitor is created,
never on a `PATCH`: a change cannot move a monitor to another team. Moving is its
own call, `PUT /t/<slug>/monitors/<id>/team/`, for the owner and admins only.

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
does every raw statement Pulse has: `seed_checks`, the roll-up, and since the Tenancy task
the statements of `orgs/services.py` and `orgs/template.py`. The time
behind uptime and coverage (`monitors/uptime.py`, `time_statement`) formats two queries
the ORM compiled into its text: the monitors' query and `retention.newest_hour()`'s,
whose values stay parameters; every value it adds is a `%s` parameter, and its tables
are unqualified (the connection's schema). The daily figures (`monitors/daily.py`,
`DAILY`, and the roll-up's `INSERT ... SELECT` of it) are built the same way: the
ORM's monitors query inlined with its own parameters, the days and times as `%s`
parameters, the outcomes and the bucket formula module constants, no value from a
request. `FIRST_ALIVE` beside it is a constant with one `%s` time.
The time each check stands for (`monitors/timeline.py`, in the roll-up's statement and
in these reads), `monitors/estimates.py` and `monitors/folding.py` (ADR 0065) are fixed
text: module constants, unqualified tables, and the hours or ids they run over as
parameters.
The reliability report (`monitors/report_sums.py`) adds seven statements, module constants
with unqualified tables over `check_days` and the daily figures' statement. What is
formatted into them is module text too: a condition on `team_id` or `monitor_id`, the
column they are added up by and one of two version tables. Ids, days, times, `limit` and
`offset` are parameters. The query string reaches none of them as text: `month` is parsed
into a date, `team` into a team of the organization, `limit` and `offset` into integers
(`tests/monitors/test_sql_injection.py`).
The trigger function of the team history (`monitor_team_history()`, ADR 0055)
builds its two statements with `format('%I.monitor_team_periods',
TG_TABLE_SCHEMA)`: the only identifier is the schema of the row being written,
quoted by `%I`, and the values (the monitor's id and team, the time) are passed
with `USING`, never formatted in. It runs with the rights of whoever writes the
monitor (`SECURITY INVOKER`, the default) and writes only its own schema's table.
The interval history's (`monitor_interval_history()`, ADR 0065) is built the same
way, with the monitor's id, its interval and the times passed with `USING`.

**The test.** `tests/monitors/test_sql_injection.py` holds both versions and runs
the same inputs through each. Through the API, the attack string is stored and
returned as a plain monitor name.

**Since the Tenancy task.** A schema name is part of SQL that cannot take parameters:
`CREATE SCHEMA`, `SET search_path`, `ALTER TABLE ... RENAME` and `ALTER SCHEMA ...
RENAME`. **Since the change that names schemas after ids** (ADR 0033), no slug
reaches a SQL identifier: a schema name is `org_` and an integer the database
generated, and the check constraint `ck_organization_schema_name_is_id` refuses any
other name. The slug check stays, before any SQL (lowercase letters, digits and
single hyphens, 3 to 40 characters, not reserved): the slug is still looked up and
is in every URL. On top of that, the identifiers Pulse's own SQL names are quoted by
`psycopg.sql.Identifier`, never formatted into the text; django-tenants quotes the
ones in its SQL itself.
`test_a_hostile_slug_is_refused_before_any_sql`, in `tests/orgs/test_organizations.py`
and `tests/accounts/test_signup_organization.py`, sends
`x"; DROP SCHEMA public CASCADE; --` and others through the service and `/signup`,
and asserts that no query ran at all. Dropping an organization nobody joined goes
through `orgs.purge.drop_schema`, as the purge does: it refuses a row whose schema
name is not `org_<id>` of its own id, then runs `DROP SCHEMA` on that name, quoted by
`psycopg.sql.Identifier`; the slug the organization is found by goes only into a
parameter.

## 7. Reading Pulse from another site (CORS)

**Attack.** A page on `https://evil.example` runs a script in a visitor's browser
that reads Pulse's answers: an organization's status API, `/t/acme/status`, or any
other endpoint, with whatever the browser would send along.

**What I tried.** `curl -D -` with `Origin: https://evil.example` on Acme's and
Globex's status API, on the 304, on the preflight (`OPTIONS`) and, with Acme's
token, on `/t/acme/monitors/` and `/t/acme/`. Then a headless Chromium on
`http://localhost:18612` calling Pulse on `http://127.0.0.1:18611`: the status
API, the same with `credentials: "include"`, and `/t/acme/monitors/` without a
token and with Acme's.

**What happened before.** No answer carried any CORS header, the preflight
included (a 200 with DRF's description of the view), so no page on another site
could read anything: the browser keeps the answer from the script. That was safe,
and also meant a customer could not show its status on its own site.

**What Pulse does now.** Only the status API answers other sites, and to every
one of them the same way, because it holds only public data
([ADR 0027](docs/adr/0027-cors-for-the-status-api.md)). Other headers left out:

```
Origin: https://evil.example                    ->  /t/acme/status
HTTP/1.1 200 OK
Access-Control-Allow-Origin: *
Access-Control-Expose-Headers: ETag

Origin: https://evil.example, If-None-Match     ->  /t/acme/status
HTTP/1.1 304 Not Modified
ETag: W/"99dcbeb4dcab3f1004565e8fe0c159c4"
Access-Control-Allow-Origin: *
Access-Control-Expose-Headers: ETag

Origin: https://evil.example                    ->  OPTIONS /t/acme/status
HTTP/1.1 204 No Content
Access-Control-Allow-Methods: GET, HEAD, OPTIONS
Access-Control-Allow-Headers: If-None-Match
Access-Control-Max-Age: 600
Access-Control-Allow-Origin: *
Access-Control-Expose-Headers: ETag

Origin: https://evil.example (with acme's token) -> /t/acme/monitors/
HTTP/1.1 200 OK
Content-Type: application/json                     <- no Access-Control-* header
```

In the browser, the script read the status and its `ETag` (200, then 304 when it
sent the `ETag` back), and was refused the rest. Chromium's console:

```
credentials: "include":
Access to fetch at 'http://127.0.0.1:18611/t/acme/status' from origin 'http://localhost:18612' has been blocked by CORS policy: The value of the 'Access-Control-Allow-Origin' header in the response must not be the wildcard '*' when the request's credentials mode is 'include'.

/t/acme/monitors/ without a token:
Access to fetch at 'http://127.0.0.1:18611/t/acme/monitors/' from origin 'http://localhost:18612' has been blocked by CORS policy: No 'Access-Control-Allow-Origin' header is present on the requested resource.

/t/acme/monitors/ with Acme's token (the browser asks first with OPTIONS):
Access to fetch at 'http://127.0.0.1:18611/t/acme/monitors/' from origin 'http://localhost:18612' has been blocked by CORS policy: Response to preflight request doesn't pass access control check: No 'Access-Control-Allow-Origin' header is present on the requested resource.
```

- A site reads nothing curl cannot already read: the page holds only public
  monitors, and no cookie or token goes with the request.
- Never `Access-Control-Allow-Credentials`; browsers refuse `*` with credentials
  anyway.
- No other endpoint sends CORS headers; the rest need a token and are not meant
  for browsers on other sites.
- Any site can show any organization's status from a script. A server could
  always do that, so a list of allowed sites would not have stopped it.

**The test.** `tests/monitors/test_status_cors.py`: the same headers on the 200,
the 304, HEAD and the preflight for no `Origin`, a customer's, another and `null`;
no `Allow-Credentials`; no query for any of it; a JSON 404 without CORS for an
unknown slug. `tests/orgs/test_every_route.py` sends an `Origin` on every route
and method, as every caller, and fails if anything but the status API answers
with an `Access-Control-` header, refused methods (405) included.

## 8. Using a stolen token

**Attack.** Someone copies Bob's token (a laptop left open, a log, a proxy) and
uses it from elsewhere.

**What I tried.** On main's runtime image, a login, then the copy of its token
after Bob tried to log out and to refresh. Then, on this version under gunicorn
with 2 workers: a refresh, the old refresh token sent again as a thief would, the
copies after it, and five refreshes at once with one token.

**What happened before.** Nothing could end a token, and nothing noticed a copy:

```
Bob's token: {'sub': '1', 'iat': 1795815996, 'exp': 1795819596} valid for 3600 s
POST /logout: 404
POST /token/refresh: 404
the copy, on /t/acme/monitors/: 200
```

**The fix.** A login is a session of 30 days in Postgres, with an access token
of 15 minutes and a refresh token that works once
([ADR 0030](docs/adr/0030-sessions.md)):

- For an account with a second factor, the password alone gives no tokens (section
  1), and a stolen access token counts as a recent code only for 5 minutes after
  the code typed for it, and not once the factor is replaced; a refreshed one
  never. The session stays proven for its life, so its refresh token is still
  worth stealing ([ADR 0056](docs/adr/0056-mfa.md)).

- Each access token names its session (`sid`), and every request checks that the
  session is open, in the query that already loads the user.
- A refresh token sent a second time ends its session, whoever sent it first: of
  Bob and the thief, the one who refreshes second ends the access of both, and
  the reuse is logged at WARNING with the user id and session id.
- Only refresh tokens' sha256 is stored, so a copy of the database logs nobody
  in; a session id is useless without `PULSE_JWT_SECRET`.

After:

```
refresh: 200
the old refresh token again: {"detail":"Invalid or expired refresh token."} 401
the newest refresh token:    {"detail":"Invalid or expired refresh token."} 401
an unknown refresh token:    {"detail":"Invalid or expired refresh token."} 401
the session's access token, 40 requests: 40 401
five refreshes at once with one token: 1 200, 4 401
{"level": "WARNING", "logger": "accounts.services", "message": "refresh token reused: session revoked", "user_id": 1, "session_id": "10019e55-2571-4b1c-9296-0218c6f936f2", ...}
```

**A lost device.** Since "Logout and session list", the owner cuts a stolen
device off without ending everyone's sessions. Tried under gunicorn with 2
workers: Bob logged in on a laptop and a phone, Eve on her own computer.

```
Eve: DELETE /me/sessions/<laptop>: 404          <- the same as an unknown id
laptop still works: 200
phone: GET /me/sessions -> phone (current), laptop
phone: DELETE /me/sessions/<laptop>: 204
the laptop's next 40 requests: 40 401           <- both workers' write counters rose
laptop refresh: 401
phone still works: 200
POST /logout: 204, then the same token again: 401
tablet: POST /logout/all: 204; desktop access 401, desktop refresh 401; Eve still works: 200
12 logins of Bob at once: 12 answered tokens, 10 open sessions, 2 "session ended by the limit of 10"
```

That run predates the amendment "Review follow-ups" of ADR 0030: a session used
within one access token's lifetime is no longer ended by the limit, up to 20 open
sessions. The tests now pin it, not a new run: 12 logins in a row leave 12 open,
and a login one token lifetime later brings them back to 10
(`test_logins_in_one_token_lifetime_can_pass_the_limit_until_the_next`); the
concurrent test still sends 12 at once, with no session counted as in use, and 10
stay (`test_twelve_logins_at_once_leave_ten_open_sessions`).

**After a leaked `PULSE_JWT_SECRET`.** Refresh tokens are not signed, so changing
the secret no longer logs everyone out. Whoever has the old secret can sign an
access token, with `via: password` and any `auth_time`, for any session whose id
they have seen in a token. So:

1. Change `PULSE_JWT_SECRET` first: only that stops tokens signed with the old one.
2. Then `make end-sessions`: a secret rarely leaks alone (`.env` or the host went
   with it), so tokens may have been taken too. It ends every open session,
   prints how many, writes no account event, and run twice ends nothing more.

A person who thinks one of their own tokens was taken ends it themselves: from a
fresh login, `DELETE /me/sessions/<id>` for that session, or `POST /logout/all`.
`make end-sessions` alone is for a theft whose victims are not known.

**A stolen API key** (since 2026-12-10,
[ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)). A key does not expire
with a person or a session, so it is built to be recognised, refused cheaply,
leaked as little as possible and ended at once:

- Format `pulse_key_` + 46 letters and digits: 8 shown in the list of keys
  (unique in the organization), 32 random, and 6 a checksum.
- Stored only as the sha256 of the whole key, shown once, in the answer that
  makes it (`Cache-Control: no-store`), never in a later answer, an error or a
  log line (`tests/apikeys/test_never_shown.py`).
- **Revoke it**: `DELETE /t/<slug>/api-keys/<id>/`, by the owner or an admin. It
  answers 401 from its next request, in every process. The list
  (`GET /t/<slug>/api-keys/`) shows each key's 8 characters and `last_used_at`,
  written at most once a minute: the key in a leaked file is found by its
  characters, and whether it is still used by its `last_used_at`.
- **What it did**: every log line of a request made with a key carries
  `api_key_id` and `api_key_prefix`, so the operator can list its requests. Its
  changes are audit entries in Postgres too, by `key:` and its 8 characters. What it
  only read is in `api`'s log alone, which others can push out (_What is still open_).
- **What it can take**: its role, never people or keys, and 120 requests a minute
  of its own and its organization's 600, never more, from any number of
  addresses; refused requests count too. People reach a key only as membership
  ids: a team's leads and roster and a monitor's contact come with `email` null
  (`orgs.serializers.shown_email`), in membership id order, never the emails'
  order, so a leaked key cannot list who is in the organization by email. A lead or admin key can still test whether an email is
  a member's by naming it as a contact, as a person with that role can.
- **Rotation** is documented, with no endpoint: create a new key, deploy it, wait
  until the old key's `last_used_at` stops moving, revoke the old one.
- A key need not expire (`expires_in_days: null`); one chosen expires after at
  most 365 days. Ended keys are deleted 90 days after they end.
- A key of a deleted organization answers 404, as an unknown slug, and its
  `last_used_at` is not written; a session or token of one of its members reaches
  nothing of it either. The organization's restore (ADR 0061, Part 3) makes them
  work again: deleting an organization is not how to end a leaked credential.

**A password reset by email** ends every session of the account in the
transaction that sets the new password, so every access token fails at its next
request and every refresh token at its claim. A login that checked the old
password just before reads the stored hash again under the person's lock and
answers 401 instead of opening a session. The link's token is made by the mail
task, never queued, stored as its sha256 and sent in the fragment of a link on
`PULSE_PUBLIC_URL` (`https://` outside development, `pulse.E031`), which browsers
never send to a server. It works once, for 30 minutes by default
(`PULSE_PASSWORD_RESET_LINK_MINUTES`, 5 to 120); only the newest link of an
account works. The request makes the same indexed read, reads the database's clock and
queues one message for every address, so its answer, headers and time are the same for
each; the message carries the account's id (or nothing) and that time, never the email,
which a worker would log on receiving it. A copy of the message makes no link once one
was made, was used or failed to be mailed after that time, nor when the time is over a
day old: a used link is never followed by a new one nobody asked for. A link's expiry is on the database's clock. A login re-hashing a
password made with older settings writes only over the hash it checked, so a reset
committing meanwhile keeps its password. It does not revoke API keys the person made, nor a live
recovery proof, which works only with the new password ([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md);
`tests/accounts/test_password_reset.py`, `test_password_reset_request.py`,
`test_password_reset_race.py`).

**The test.** `tests/accounts/test_refresh.py` and `test_refresh_race.py`: a reuse
after one and several rotations ends the session and writes one `refresh_reused`;
two refreshes with one token on two real connections give one 200 and one 401;
a revocation committed during a refresh wins. `test_sessions.py`: an ended or
expired session's access token answers 401, a token without `sid` too, and no log
line holds a token.

## The API documentation

Not an attack tried, but a decision that touches the same surface
([ADR 0028](docs/adr/0028-api-documentation.md)).

- **Public on purpose.** `/schema` and `/docs` need no token. They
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
- **No script from another origin runs on the page.** Swagger UI's files are
  served by Pulse from `/static/`, not from a CDN, with no
  `Access-Control-Allow-Origin` and no HTML page among them, and the page answers with a
  Content-Security-Policy: scripts, styles, fonts and images from Pulse only,
  `connect-src 'self'`, `frame-ancestors 'none'`, no inline script or style.
  `X-Frame-Options: DENY` holds too.

```
$ curl -sI localhost:8100/docs | grep -i content-security
Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; worker-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
```

**The test.** `tests/core/test_docs_routes.py`: both answer without a token
and with an invalid one, set no cookie, run no inline script, load only files under
`/static/` and answer 429 in JSON on the 61st request of a minute.
`tests/core/test_openapi.py`: the examples hold no real-looking token and only
`.example` hosts. Checked by hand in Chrome: no request leaves Pulse's origin on
`/docs`.

## Dependencies and images

What runs in Pulse and builds it is pinned, watched and scanned
([ADR 0043](docs/adr/0043-supply-chain-checks.md)):

- **Pinned.** Every Python package by version (`requirements*.txt`), every base
  image by tag and digest (`python:3.14-slim@sha256:...`), every GitHub Action by
  commit with its version in a comment. `tests/test_supply_chain.py` fails on an
  action or a base image pinned any other way.
- **Watched.** Dependabot (`.github/dependabot.yml`) opens PRs for new versions of
  the packages, the base images (daily), the compose images and the actions.
  Non-security updates wait 7 days, so a hijacked release is usually pulled
  before it is offered; Dependabot never runs a package's build code
  (`insecure-external-code-execution: deny`). Its PRs run CI with the read-only
  token and no secret, like any PR.
- **Audited.** Every CI run, and every Monday, `pip-audit` checks both
  requirements files against PyPI's and OSV's advisories; any known
  vulnerability fails.
- **Scanned.** The runtime image and the backup image (which holds every dump
  and the database login) are scanned with Grype; a High or Critical with a fix
  fails. The backup image installs Debian's security updates at build time, as
  the official Postgres image lags them. Its restic is built from the release's
  source, downloaded with `ADD --checksum`, the sha256 of its release's signed
  checksums (a test fails on a download without one), in a `golang` stage pinned
  by digest, so a Go fix arrives as a Dependabot PR; a fix in a Go module, or a
  new restic release, is bumped by hand ([ADR 0052](docs/adr/0052-offsite-backups.md),
  [ADR 0043](docs/adr/0043-supply-chain-checks.md) amendment 2026-12-17). The
  runtime image installs no updates, except a Debian fix pinned to its version
  while no base digest carries it yet (the same amendment).
  Every Monday, `image-scan.yml` runs the
  same scan on what production runs: the newest release's two images, and the
  postgres and redis digests of that release's `compose.yaml` (ADR 0053,
  D8, amended 2026-12-18). It is off the merge and release paths. An image that could not be
  pulled or scanned to the end is red and never reported clean. Its `report` job,
  the only one with `issues: write`, comments on or opens one issue for findings
  and one for a scan that could not complete; an issue holds the run's link and,
  per finding, published advisory data (id, package, versions, advisory URL) in
  code spans, never Grype's raw output, paths inside the image or a secret
  (DEBUGGING.md, _When a supply-chain check fails_).
- **Shipped as tested.** A release builds `pulse` and `pulse-backup` once (from
  this release on, the `version` job refuses a tag on a commit `main` does not
  contain; see _What is still open_ for what that does not stop), runs
  CI and the scans on those digests, and only then tags them; a host runs both
  from the registry and builds nothing. The release page lists the digests and
  carries them as the file `release-images.txt`, attached before the page is
  published and locked from then on (immutable releases). A host runs only those
  digests: before anything starts or migrates, `deploy/release` reads that file
  from the release (over HTTPS, from the repository the checkout was cloned
  from), pulls each image by its digest, under the name the file gives (lower
  case, ending in `/pulse` or `/pulse-backup`) or a mirror's, and checks that the
  registry's tag names the same, then hands the recorded names and digests to
  `compose.release.yaml`, which refuses to start without them. The name adds
  nothing that write access to the repository does not already give: the digest
  pins the bytes, and the registry's tag is checked where the record says. A tag moved in the registry stops the upgrade
  with `not upgrading; nothing was started or migrated`. The version from `.env`
  is checked against the tag's pattern before it reaches a URL or a command, and
  the file's lines are matched, never evaluated. v0.2.0, released before the file,
  is checked against the digest committed in `deploy/releases-without-metadata.txt`
  ([ADR 0053](docs/adr/0053-deployment-artefact.md), amended 2026-12-18).
- **Pinned only: the link checker.** `.github/check-links` runs lychee's image, by tag and
  digest, in CI and in the pre-commit hook. Nothing offers its updates or scans it
  ([ADR 0064](docs/adr/0064-documentation-by-audience.md)). It has no network and no secret,
  sees the checkout read-only (a developer's untracked `.env` with it) and takes no setting
  from it, so all it can do is print.
- **Described.** Each released image, `pulse-backup` included, carries an SPDX
  SBOM and SLSA provenance (README, _Releases_).

An exception is a review decision, never a quick fix: a dated entry in
`.grype.yaml`, or a dated `--ignore-vuln` line in CI's audit step, each with a
reason and a date at most 30 days ahead, after the ways back to green in
DEBUGGING.md, _When a supply-chain check fails_. A test fails on a missing date, a
past one or one more than 30 days ahead, and on a step made unable to fail
(`continue-on-error`, `if:`, `||`); both files need a security review
(`sensitive-paths.txt`).

## Secrets

`.env` has never been committed. `git log -p --all | grep -iE "password|secret|token"`
matched 335 lines on D8, all of them names, placeholders (`change-me`) or test
values. D9 adds more of the same kind: CI's throwaway values and test strings.
One real-looking value is in the history: the `django-insecure-...` key that
`startproject` generates, committed and replaced by `DJANGO_SECRET_KEY` on the
first day. It is not in use.

On a production host `.env` holds every secret: it is the deploy account's, mode
600, and `make deploy-check` refuses any other mode before it runs Docker
(`chmod 600 .env`). A copy of its secrets lives in the operator's password manager,
off the host (docs/DEPLOY.md, _First deployment_).

`PULSE_METRICS_TOKEN`, optional, lets its holder see which part of Pulse failed in
`/ready/pipeline`, and nothing else (no data, no write). At least 32 characters or
blank (`pulse.E041`, whose message never prints it); it is never logged. Rotating it:
a new value in `.env`, `make up`, then the new value in the poller; between the two,
the poller sees only `ok` or `degraded`.

### In the audit log

Audit entries (`audit_events`, in each organization's schema) and operator events
(`public.operator_events`) never hold a password, an invite token, an API key, a
refresh or access token, a recovery proof, nor any of their sha256s: an invite is
recorded by its email, role and expiry, a key by its name, prefix, team, role and
expiry, a recovery proof by its id. They do hold emails (the actor's, the person a
change is about, an invitee's) and the origin of a monitor's URL: its scheme, host
and port, and whether the rest changed (_In a monitor's URL_). A destination's
entries hold what its answers show and whether its credentials changed.
`tests/audit/test_no_secrets.py` signs up, invites (by hand-over and by mail,
with a resend), joins, makes and revokes a key,
changes a team and a monitor (whose URL holds a token in its query, then in its
path), issues and ends a recovery proof and ends every
session, then looks for each secret and its sha256 in every row of both tables.
Entries are in the organization's schema and nowhere else
(`tests/audit/test_isolation.py`).

### In the logs and in CI

The logs are JSON on stdout and are read by whoever operates Pulse, so they must
not become a second place where secrets live. Never logged: query strings,
request headers (the `Authorization` token among them) and request bodies (the
password on `/login`, `/reauth` and `/signup`, the refresh token on
`/token/refresh`, an invite's token on `/signup` and `/invites/accept`, a recovery
proof on `/login`). A recovery proof is printed once, by the command that issues it,
to the operator's terminal, and stored only as its sha256; so is an owner
invitation's token, by `make create-organization` and `make resend-owner-invite`
while mail is off (with mail on they print none: it goes by mail),
and neither the operator log nor the audit log holds it, nor the owner's email in
the operator log (`tests/audit/test_no_secrets.py`, `tests/orgs/test_onboarding.py`). The
line per request has the path only, and a text its caller chose is cut at 128 bytes in every
line about a refused request (`tests/core/test_anonymous_lines.py`);
monitors are logged by id; httpx's line per outgoing request, which has the full
URL, is off, and so are httpcore's at `DEBUG`, which have the host called
and the answer's headers, `Set-Cookie` and a redirect's URL included (`tests/core/test_logs.py`).
`tests/core/test_request_id.py` checks that a password, a token and a
query string sent to the API appear in no line, and
`tests/accounts/test_sessions.py` checks that no access or refresh token does
through a login, a refresh and a reuse. A line written for an organization
names it by its public id and its slug, as in its URLs, never by a member's email,
its integer id or its schema name.

Postgres has a log of its own. By default it keeps the whole statement of every
refused write, with its values, and the row: a signup with a taken email left the
argon2 hash of the password just typed, a monitor with a taken name its full URL.
`compose.yaml` starts it with `log_min_error_statement=panic` and
`log_error_verbosity=terse`, so a refusal is one line that names the constraint.
CI's `compose` job makes both refusals and reads the server's log
(`.github/database_log_smoke.py`). A Postgres that Pulse does not start, a managed
one, needs the same two and a plain-text log: as CSV or JSON it keeps the row
whatever they say. docs/OPERATIONS.md, _Postgres's own log_, has the whole list.
Pulse's own log stays sensitive in one case: an error nobody expected is there with
its traceback, whose text can hold the refused row.

Mail is logged by its `Message-ID`, the recipient's domain, its kind and the
relay's code; never the address, the subject, the body, the relay's login or its
password. `outgoing_mail` keeps the same and no more
(`tests/core/test_mail.py::test_the_record_has_no_column_for_an_address_or_the_content`).

An API key and its hash are never logged and never returned after the answer that
makes it; a request made with a key logs its id and its 8 shown characters
(`tests/core/test_request_id.py`, `tests/apikeys/test_never_shown.py`). A key that
reaches the repository is caught by gitleaks: `.gitleaks.toml` adds a rule for
`pulse_key_` and its 46 characters to gitleaks' own, and allows only the one
example key of the API's documentation and, in `.env.production.example` only,
the empty `PULSE_JWT_SECRET=` followed by `PULSE_JWT_TTL_SECONDS=<digits>`, the
pair gitleaks' generic rule reads as a secret, and the four exact placeholder
values of `PULSE_SECRETS_KEY` the repository has published, each the base64 of a
phrase that says it is not a secret (`tests/apikeys/test_gitleaks_rule.py` pins
all three allowances). Anyone can open what those four seal, so with `DEBUG` off
every process refuses to start with one of them in `PULSE_SECRETS_KEY` or
`PULSE_SECRETS_KEY_PREVIOUS` (`pulse.E033`, `core/system_checks.py`); only
`.env.example` still holds one, and CI, the start checks' test and the load test
make a key per run. In the scans Pulse runs (`gitleaks
git` in CI and, with `--staged`, in the hook) a value set there, or any other next
line, is still found; `gitleaks dir` applies the path alone and skips that whole
file. The pre-commit hook refuses a commit that
stages one; CI downloads the same gitleaks release, checks its sha256, and scans
every commit of the branch (`tests/apikeys/test_gitleaks_rule.py` holds the rule
and the versions together).

`.github/workflows/ci.yml` contains values named like secrets
(`DJANGO_SECRET_KEY: ci-only-not-a-secret`). They configure a database and a
Redis that exist for one run. Its `compose` job makes an `.env` from
`.env.production.example` with secrets generated for the run, and never prints it
or `docker compose config`, which would. The release logs in to ghcr.io with the workflow's
own `GITHUB_TOKEN`, and only its `build` and `promote` jobs have `packages: write`:
they run no code of the repository beyond the two Dockerfiles' builds and
`.github/promote_images.py` (standard library only, from a checkout that keeps no
token), and no test or scanner. That script never moves a version's tag: it reads
both images' tags first and refuses, with nothing changed, when one names another
digest or cannot be read. Every action is pinned by commit, so a moved tag cannot run in
those jobs. The release's `ci` job, which calls `ci.yml`, has `packages: read`:
its `ci`, `backup`, `compose` and `compat` jobs pull the release's candidates by
digest (a tag could be moved between the test and the promotion, so a reference
by tag fails the step), and `compat` pulls the last release's image for the
release drill; the drill's env file is written on the
runner from those same values and never printed. The oasdiff binary it downloads
is checked against a pinned SHA-256 before it runs
([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)).

The release's `notes` job is the only one with `contents: write`, which it needs
to publish the release page: it runs `.github/release_notes.py` and `gh` only,
after `promote`, from a checkout that keeps no token, and every value reaches its
shell through `env:`; the page's text is the repository's own (the upgrade notes
on `main`, the changelog of its pull requests).

One credential is stored: `RELEASE_TAG_KEY`, the private half of a deploy key that pushes
release tags ([ADR 0075](docs/adr/0075-release-pull-request.md)). It is a secret of the
GitHub environment `release`, which gives it only to a run on `main`, and only after an
approver the environment names said yes to that run. One job uses it, `tag` in
`.github/workflows/release-tag.yml`: it checks the merged commit out with it and runs `git`,
and no script of the repository, no package and no action but GitHub's `checkout`, pinned by
commit. The job before it reads the version from the merged files, never from a commit's or
a pull request's text, refuses a commit that is more than a release, and does not let `tag`
start unless the environment has an approver and names one branch, `main`, and no other.

What holds with it: write access to the repository is not enough to release. Merging a
release pull request asks for a release; the approver starts it. What does not: `main`
enforces no review, so anyone with write access can merge a change of these workflows. It
gets the key only if the approver approves its run, and that can be the run of a real
release, with the right name and version. So approve only a run of _Release tag_ for the
version you mean to release, and only after reading what changed under `.github/` since the
last release, in a checkout, with the commands of [README, _Cutting one_, step
2](README.md#cutting-one). A changed workflow could change the run's summary, and anyone with
write access can also make a branch or a tag with a misleading name, or a `.gitattributes` that
hides a file's changes. The commands name nothing such a person can take over, and show every
commit; `tests/test_release_commands.py` runs them against these tricks. What remains is a
harmful change that the approver reads and takes for a harmless one.

The key does not expire. Whoever holds it, until it is deleted, can release without the
approval, with contents of their choosing:

- push any branch and any commit, workflow files included;
- create any new `v*` tag, on any commit. GitHub runs the `release.yml` of the commit the tag
  names: one they wrote, or an old one without today's checks (v0.1.0's and v0.2.0's do not
  ask whether the commit is on `main`, and move `latest`). Either publishes images, and the
  first also a release page with digests that hosts accept;
- through a workflow on a branch they push, what `GITHUB_TOKEN` can do, as anyone with write
  access can: write packages, edit or delete a release page, open a pull request. Assume
  that it can also merge one into `main`: the ruleset asks for checks by their names, which a
  workflow they wrote can carry too, and for no approval (read in the settings, not tried).

It cannot push to `main` directly, move or delete a release's tag, read another secret, or
change a setting, a ruleset or a deploy key. What to do when it leaks:
[docs/DEVELOPMENT.md, _The release approval_](docs/DEVELOPMENT.md#the-release-approval).

`.github/workflows/release-pull-request.yml`, which keeps the release pull request, holds no
stored credential: its `GITHUB_TOKEN` can write contents and pull requests, as anyone with
write access can, and cannot create a `v*` tag. Beside it run release-please's action, pinned
by commit, and scripts of `main`, standard library only; nothing from the pull request's own
branch, which anyone with write access can push to.

### The relay's password

`PULSE_EMAIL_PASSWORD` is the login Pulse sends mail with (docs/OPERATIONS.md,
_Sending mail_). It is in `.env` only: the production template leaves it blank, the
development one has none (Mailpit takes mail without a login), and no test or file
holds a real one. It is never logged, never in an error Pulse raises, and never
printed by `make send-test-email`; the relay's own words are logged with the
password replaced by `[...]` everywhere, and the login where it stands alone as a
word (a short login would otherwise cut other words apart)
(`tests/core/test_mail_smtp.py::test_no_log_line_holds_the_address_the_content_or_the_login`).
It must be ASCII (`pulse.E023`): smtplib sends the login in ASCII only, and
its error for another character names that character and its position. It
crosses the network only inside TLS: `PULSE_EMAIL_SECURITY=none` with a password
stops Pulse at start (`pulse.E020`), and so does `none` with `DJANGO_DEBUG` false
(`pulse.E021`); `starttls` refuses a relay that does not offer it, and the relay's
certificate is verified against its host name, so a man in the middle gets neither
the login nor the mail.

Rotating it, on the production host:

1. At the relay's provider, create the new password (or a second login), keeping
   the old one working.
2. In `.env`, `PULSE_EMAIL_PASSWORD=<the new one>` (and `PULSE_EMAIL_USER` for a new
   login), then `make up`: `api`, `worker`, `deliveries`, `scheduler` and `beat` start again with it.
3. `make send-test-email TO=<your address>`: it prints `relay answered 250`.
4. At the provider, delete the old password.

Undo before step 4: the old value in `.env`, then `make up`.

### Rotating DJANGO_SECRET_KEY

`DJANGO_SECRET_KEY` keys two things: the HMACs that name an email's
wrong-password count and its password-reset count in Redis (section 4), and the
HMAC of the password hash a login's second step is checked against (section 1,
_A login with a second factor_). Nothing handed out or stored is signed
with it: no sessions, messages or admin are installed, access tokens use
`PULSE_JWT_SECRET`, refresh tokens and invite tokens are stored as hashes, alerts
are signed with each webhook destination's own secret. So rotating it logs no one out and breaks no token,
refresh token, invite, reset link or alert; the per-email counts start again, the
wrong-password ones live a minute and the reset ones an hour, and a login waiting
for its code (5 minutes at most) answers `mfa_challenge_expired`: log in again. `tests/accounts/test_secret_key_rotation.py` holds both, and fails the day
something new uses the key (then this section changes, with
`SECRET_KEY_FALLBACKS`).

| Key in `.env` | Protects | Changing it | Steps |
| --- | --- | --- | --- |
| `PULSE_JWT_SECRET` | access tokens' signature | every access token fails; refresh tokens keep working | section 8, _After a leaked `PULSE_JWT_SECRET`_ |
| `DJANGO_SECRET_KEY` | the Redis keys of the per-email wrong-password and password-reset counts; the password mark of a login waiting for its code | the counts start again; such a login starts again; nothing else | below |
| `PULSE_SECRETS_KEY` | every webhook URL, webhook secret and Slack URL kept in the database, every account's second-factor (TOTP) secret, and the same in every dump | with the old key in `PULSE_SECRETS_KEY_PREVIOUS` until `make reencrypt-secrets` moves them all, nothing stops working. Dumps taken before still open with the old key, so after a leak the destinations' URLs and secrets are replaced at their source too, and every person with a second factor moves it to a new secret | docs/CONFIGURATION.md, _The secrets key_ |

When: after `.env` or the host leaks (then rotate all three, the JWT secret
first), or by policy. On the host, in the checkout the stack runs from:

1. Print a new key. Changes nothing:
   `python3 -c "import secrets; print(secrets.token_urlsafe(50))"`
   (`secrets.token_urlsafe(50)`: 50 random bytes, about 67 characters).
2. In `.env`, replace the value after `DJANGO_SECRET_KEY=` with it. It must
   differ from `PULSE_JWT_SECRET`. Undo: put the old value back (nothing depends
   on it, so another new key works as well).
3. `make up` (for a release, `PULSE_VERSION=<tag> make up`): compose recreates
   `api`, `worker`, `deliveries`, `scheduler` and `beat`, whose environment changed, and they read the new
   key. It returns once every service passes its health check, and fails naming
   the one that does not. Undo: step 2's undo, then `make up` again.

### In a monitor's URL

A monitor's URL is not a secret. It is in every answer about the monitor, read by
every member of the organization
([ADR 0036](docs/adr/0036-visibility-inside-an-organization.md)), and it is in
every dump.

- A user name or password in it is refused: `POST` and a `PATCH` of `url` answer
  400 `{"url": ["A URL must not hold a user name or password: every member of the
  organization can read it."]}`, for a user name alone, a password alone, both,
  either empty or percent-encoded, and an IPv6 host. Any `@` before the host
  counts; one in the path, the query or the fragment is accepted. The check reads
  the URL with `urlsplit`; httpx, which sends the request, ends the host part at
  the same characters, so an accepted URL sends no credentials.
- A token in the query string (`?token=...`) cannot be told from an ordinary
  parameter and is accepted. The `url` description in `/docs` says every member
  of the organization can read it and that no token or other secret belongs in
  it.
- A database from before the rule may hold such URLs. The release that brings the
  rule migrates no schema while a monitor of any organization has one: it names
  each by its organization's slug and its id, never by its URL, and the operator
  can list them before starting the new code (`make preflight`; README,
  _Running one_ and _Troubleshooting_). None is kept silently, and none is
  rewritten without its organization knowing, since its target may need them.
- The audit entries of the monitor's creation, its changes and its deletion keep
  only the URL's origin (`https://api.example.com/…`, `core/shown_urls.py`) and,
  when the URL changed, `url_changed`, decided on the full URLs
  ([ADR 0044](docs/adr/0044-audit-log.md), amended 2026-12-25): neither a token
  after the host nor anything computed from it enters the log. An alert's email
  shows the same origin. Entries written before held the URL as typed;
  migration `audit.0002` rewrote them in every organization. Dumps taken before
  that migration still hold them, until `PULSE_BACKUP_KEEP_DAYS` and the off-site
  retention remove them.
- Deleting the monitor does not remove its URL at once. A deleted monitor stays in
  the organization's schema until the purge the night after its `purge_after`
  ([ADR 0059](docs/adr/0059-purge.md)), and in every dump taken meanwhile until
  `PULSE_BACKUP_KEEP_DAYS` and the off-site retention remove it. The purge keeps
  ids, times and counts only, and the monitor's delivery history stripped of its
  content (below); the audit entries keep the URL's origin (above).
  A token that was ever in a monitor's URL is treated as exposed to every member
  and to whoever reads the database or its dumps, and is rotated at the service
  it opens: neither deleting the monitor nor the audit migration takes it back
  ([ADR 0048](docs/adr/0048-soft-deleted-monitors.md)). Until `purge_after`,
  `GET /monitors/deleted/` returns a deleted monitor's URL to every member and
  every key that may read monitors, those who joined or were made after the
  deletion included.
- A check that needs credentials has nowhere to put them yet. When authenticated
  checks are built, their fields are write-only: never returned (`"set": true`
  instead), kept when an update sends `null`, never logged or sent in an alert,
  encrypted at rest.

`tests/monitors/test_url_credentials.py`, `tests/orgs/test_preflight.py`.

### In the backups

A dump holds every organization's data and every account's email and password
hash ([ADR 0029](docs/adr/0029-backups.md)). The `backups` volume is mounted by the
`backup` service only, whose user alone can open the directory (mode 0700), and
each dump is mode 0600, written under that user's umask of 077 so no other
process can read a half-written one. The service gets only the database's login
from `.env`, not `PULSE_JWT_SECRET` or `DJANGO_SECRET_KEY`, and those keys are
never in the database: a stolen dump cannot sign a token. Nor does it get `PULSE_SECRETS_KEY`: the destinations' secrets in a stolen
dump stay sealed (_Sealed in the database_). Keep the keys apart from the dumps.
Locally the dumps are on the same disk.

### Off-site

Each dump is copied off-site with restic when `.env.backup` names a repository
([ADR 0052](docs/adr/0052-offsite-backups.md)), encrypted before it leaves (AES-256,
every byte authenticated by a MAC when read back), so the storage provider and a
stolen storage key read nothing.

- **Where the secrets are.** The repository's address, its password and the
  storage's credentials are in `.env.backup`, which compose gives to `backup` only
  (`tests/test_project_files.py` fails if another service names it): `api`,
  `worker` and `beat`, which fetch customers' URLs, never hold the means to read or
  hide the copies. `backup.py` hands them to restic through the subprocess's
  environment, never its arguments (`ps` shows those), and builds that environment
  itself from `PULSE_BACKUP_OFFSITE_*` names it knows, so restic's own variables in
  the container are never read and an unknown name is refused. An SSH key
  or a Google key is written to a file only while restic runs, mode 0600, outside
  the `backups` volume. SFTP refuses a server whose host key is not the one given
  (`StrictHostKeyChecking=yes`): no trust on first use.
- **What is shown.** Every reason logged, printed, written to `/backups/.offsite`
  or refused passes through one function that removes the password, every
  credential whose restic name says key, secret, token, password or SAS, and the
  address's user and password, as given and URL-decoded; an address is
  printed with its user and password as `***`. A setting that cannot work is
  refused naming the variable, never its value.
- **What the server's login may do there** depends on the storage the operator
  chose (README, _The off-site copy_, compares them; Pulse chooses none). A
  rest-server with `--append-only` refuses every delete and overwrite. On S3-compatible
  storage: put, get, list and add delete markers on one bucket, versioned and
  object-locked in compliance mode for the days kept plus a week; never delete a
  version, bypass a lock or change the bucket. An SSH server's account can delete
  and overwrite: only that machine's own snapshots protect the copies from whoever
  holds the Pulse host. The rights of the storage in use are checked at handover
  (docs/RESTORE.md, _To do at handover_); not yet.
- **Threats.** A stolen storage login: ciphertext only. Under S3 it can hide
  objects behind delete markers, and, since it may `PutObject`, write new current
  versions over the repository's own files (`config`, `keys/`, the index): restic
  then reads garbage and says `wrong repository password` or `repository contains
  errors`. The locked older versions survive, and the provider's version tools
  bring them back (docs/RESTORE.md, H2). Under SFTP it can delete them. A stolen server: reads the copies, as it reads the
  database (it holds the password); cannot destroy a locked version or anything on
  an append-only rest-server; can stop new copies, which `backup`'s health shows. A
  lost password: every copy is unreadable, so it is kept in the secret store with a
  sealed copy apart from the server and the backups (docs/RESTORE.md, _Before you
  start_). A drill machine writing to production's repository: RESTORE.md's H1
  sets `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true` and H2 checks it, so that machine
  never uploads, checks, prunes or unlocks; where the storage has one, its login
  also cannot change the copies, and list and fetch take no lock. A rehearsal
  machine sending to production's customers: it stops at A6, and starts Pulse only
  after a new `PULSE_SECRETS_KEY` (the destinations cannot be opened) and no mail
  relay (and, for a release before 0.3.0, `PULSE_WEBHOOK_URL` where
  nothing listens), checked by `make check-secrets`;
  RESTORE.md, step 4 of _After a lost host_, lists each way out with what stops
  it. Its monitor checks still reach customers' addresses, as production's do.
- **Pulse's keys stay off the dumps' side.** One of them in `.env.backup` (made
  from `.env`, say) would reach `backup` beside the dumps it opens: `backup.py`
  refuses it by name, never printing its value, and health fails.
- **What restic prints.** Its output is decoded with replacement characters, so
  bytes that are not text never skip the redaction; an unexpected error is logged
  by its type alone. `Offsite`'s repr leaves out the address, the password, the
  credentials and the SSH key.

### Sealed in the database

A webhook destination's URL and signing secret, and a Slack destination's URL,
are credentials: a URL often carries a token in its path. They are kept sealed
with Fernet under `PULSE_SECRETS_KEY` (`core/encryption.py`,
[ADR 0046](docs/adr/0046-destinations.md)), with the id of the key that sealed
them; the row keeps in clear only what may be shown: a webhook's scheme, host and
port (`core/shown_urls.py`), Slack's team and channel ids too, and no digest of
the URL. A dump therefore reveals the shown hosts and ids and email destinations'
addresses, never a URL or a secret. The key is required at start and checked to be a Fernet key
(`pulse.E026`); it is never in a dump and the `backup` container never receives
it (`tests/test_project_files.py`). A key change keeps the old key as
`PULSE_SECRETS_KEY_PREVIOUS` until `make reencrypt-secrets` has moved every
secret (docs/CONFIGURATION.md, _The secrets key_); `make check-secrets` and `make restore-check`
say how many secrets do not open with the configured keys. A deleted destination
keeps its sealed credentials until the purge (after 30 days by default), and a restore
makes them usable again: a leaked webhook URL is revoked at its service. One
past `purge_after` loses its sealed credentials and its configuration from its
row at the purge: deleted, or emptied and kept by name while a delivery names it
([ADR 0059](docs/adr/0059-purge.md)); dumps taken before keep them sealed. Its
deliveries stay, their error text and their attempts' shown targets cleared; the
notifications they belong to are left whole, since other destinations share them.
Its audit entries keep its configuration (_What is still open_).

Through the API a webhook's signing secret is answered once, in the `201` that
makes it, with `Cache-Control: no-store`; no later answer, log line, audit entry
or error holds it or the full URL (`tests/notifications/test_destinations.py`,
`tests/audit/test_no_secrets.py`). Destinations are the owner's and admins' to
list and change; a member gets `403` first, and no API key may touch them
(`key_not_allowed`): a leaked key could otherwise move an organization's alerts
to a URL of its choosing. Making or restoring a destination, giving one a new
URL or address, switching an inactive one back on, and deleting one need a
password typed in the last 5 minutes, so a stolen session alone cannot add a
receiver of every alert, nor revive one an admin switched off after a leak (the
owner's decision, 2026-12-14, ADR 0046). The switch-on is checked again under the
row's lock, so one switched off meanwhile is not revived without it
(`tests/notifications/test_destination_races.py`). While the destination has open
incidents, a new URL or address and a delete also need `?confirm=true` (409
`open_incidents` otherwise), since its endings would go to the new address or
nowhere.

The delivery log ([ADR 0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md))
shows where each attempt went as the destination shows it: a webhook's scheme and
host, Slack's first two parts, a mailbox's address. It is the owner's and admins'
as destinations are: a member gets `403` before any lookup, and an API key
`key_not_allowed`. Reasons and errors are codes and status codes, never a
receiver's body or a header (`tests/notifications/test_delivery_log.py` reads every
answer and log line for the URL's path, its token and the secret), with one
exception: a mail the relay refused for good keeps the relay's reply, every address
in it replaced (`core.mail.shown`). The reply can still name the mailbox's local
part or domain alone, so only the log shows it. A monitor's alerts, which every
member and key reads, name each destination (`name`, `layer`) and never where it
points, and give that refusal's reply code only
(`tests/monitors/test_alerts_view.py`).

**Sending a delivery again by hand** ([ADR 0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md))
is the owner's and admins' too (`MANAGE_DESTINATIONS`, behind their second factor;
never an API key). It sends nothing in the request: the row goes back to `pending`
and the `deliveries` worker claims it as any delivery, so the address is judged
again at its attempt, a destination switched off or deleted meanwhile stops it, and
a monitor's purge (`content_purged_at`) is checked under the retry's locks and again
right before the request. It reaches only the destination the delivery already
went to, about the same event and with the same `webhook-id`; a webhook's body has the
next `attempt` and is signed again, with a new time. At most 60 retries an organization a
clock hour, counted in Redis under a key that carries the schema (Redis down:
`503`). Another organization's delivery id answers the unknown id's `404`
(`tests/notifications/test_retry.py`). Its audit entry keeps the ended cycle's
codes and counts, never its error text: the log reads that from the cycle's last
attempt, which a purge clears, so a retried delivery's purge leaves none of the
relay's words behind (`tests/monitors/test_purge_history.py`). Once a purge stripped
the delivery, the log shows neither the error nor who retried.

A second factor's TOTP secret is sealed the same way (`mfa_factors`,
`MfaFactor.ENCRYPTED`), so `make reencrypt-secrets` and `make check-secrets` cover
it; it is unsealed only to check a code. Recovery codes are kept as their SHA-256
(ten random characters from 31, about 50 bits each, as API keys are kept). The
secret and the `otpauth://` URI are answered once, in the `201` of
`POST /me/mfa`, and recovery codes once, in the answer that made them, all with
`Cache-Control: no-store`; none of them reaches a log line, an account event or an
error (`tests/accounts/test_mfa_secrets.py`). A secret no configured key opens
answers 503 and logs `mfa secret unreadable` with the account's id: never let in.

### In a restore

A restore must not hand an organization's data or access to someone else
([docs/RESTORE.md](docs/RESTORE.md)):

- One organization is named by its public id, never by its slug, which another
  organization may hold since the dump. A plan comes first, and nothing is written
  without `CONFIRM=yes`.
- Nothing is overwritten or merged: the restore is refused when the schema exists,
  when a row has the organization's id or public id but is another organization,
  when another organization holds its slug, and, when its memberships come back
  with it, when a member's email or account id belongs to another account now. So
  an account that got a restored member's id after an older full restore does not
  become the restored organization's owner.
- With the organization's row still there, its memberships are left as they are:
  a member removed since the dump stays removed. When the row comes back with its
  memberships, the plan lists each one and the accounts that come back with the
  dump's password; a full restore lists the memberships it gives back that were
  removed since. Those people have access again until someone removes it.
- Undoing a restore, or dropping the database kept from before one, says what it
  would drop and acts only with `CONFIRM=yes` typed on the command line.
- A dump is run as SQL by the database's owner when restored: only the service's
  own dumps, and the copies kept with the same care, are restored.
- Restored sequences move a million ids ahead, so a token of an account the
  restore took away does not name the next account to sign up, unless more than a
  million accounts signed up in between.
- After a full restore, `make restore-clear-redis` empties the task queue, the
  cache and the locks, so no task or cached page from after the dump reaches the
  restored data.
- A full restore brings back every session the dump held, a thief's ended since
  included, and a refresh token used since works once more: `make end-sessions`,
  run right after the restored Pulse starts, ends them all. An account a restore of
  one organization brings back comes without its sessions and account events.
- **Revoked API keys come back.** A key lives in its organization's schema, so a
  restore of that organization, or a full one, brings its keys back as they were
  at the dump: a key revoked since works again. [docs/RESTORE.md](docs/RESTORE.md)
  says how to find them (the `api_key_revoked` log lines since the dump) and
  revoke them again, right after the restore.
- **Removed second factors and spent recovery codes come back.** A full restore
  brings back each account's factor and recovery codes as the dump had them: a
  factor removed since (a phone stolen) works again, so does one moved to a new
  phone since (and the new phone's does not), and so do recovery codes replaced
  since (a leaked sheet) or used since. [docs/RESTORE.md](docs/RESTORE.md) A7 says
  who acts: everyone who removed or moved a factor or replaced or used recovery
  codes since the dump does it again, and someone without the restored factor
  asks for the operator's reset. A restore of one organization brings each
  account it adds back with its factor and codes as the dump had them, so the same
  holds for those; an account still there keeps its own. A restored factor opens
  only with the secrets key of the dump's time, which the plan names by its key id
  and B8 checks; without it, a code from the app is refused with a 503, never let
  through, and the recovery codes, kept as hashes, still work
  ([ADR 0056](docs/adr/0056-mfa.md), [ADR 0029](docs/adr/0029-backups.md)).

## What is still open

| Limit | Effect |
| ----- | ------ |
| A purged destination's address or shown URL stays in the audit log, and its name in the delivery log | the purge removes the sealed credentials and the configuration from its row and its deliveries' error text and shown targets, but its `destination.*` audit entries keep `config` (an email address; a webhook's or Slack's origin, team and channel ids) until audit retention, and the row keeps its display name while a delivery names it; none is a credential (tickets 60, 61; ADR 0059) |
| A purged monitor's name and URL origin stay in the audit log | the purge removes the monitor's rows and keeps ids, times and counts only, but `monitor.created` and `monitor.updated` keep its name, its URL's origin and its assertions, and a hand-opened incident's entry its cause, until audit retention (ticket 60; ADR 0059) |
| A purged monitor's delivery history is kept, stripped | its notifications, deliveries and attempts stay until delivery retention (ticket 61, not built: until then without limit) or their organization's deletion, with ids, codes, counts and times; the payload (name, cause, who deleted it), the last error (a relay's reply can hold an address) and each attempt's error and shown target are cleared, and the database refuses content on a stripped notification and a reason that is not a code. Stripped is not anonymous: the ids and times can be joined to other records. A destination's display name stays while deliveries reference it (ADR 0059, "Delivery history after a purge") |
| A worker can send once after its last check | right before a request the worker checks its lease, the notification and the destination; one that pauses between that check and the request can still send a delivery whose monitor was purged or whose destination was deleted or switched off meanwhile. A URL or address changed after the attempt was claimed is used from the next attempt on: this one goes to the old one. No transaction is held across a network call (ADRs 0054, 0059) |
| A release tag on a commit outside `main` is refused only by the tagged commit's own workflow | GitHub runs a tag's `release.yml` from the tagged commit, so `version`'s check catches a mistaken tag on a commit that carries it, not a tag on an older commit without it, a branch that removes it, or a commit merged and later reverted. What holds is the release procedure and GitHub's rulesets: only an admin, or the deploy key a release gets once it is approved ([_Secrets_](#secrets), [ADR 0075](docs/adr/0075-release-pull-request.md)), can create a `v*` tag, and nobody can move or delete one. That exception is for every deploy key of the repository, and only an admin can add one. But once that tag exists, anyone with write access can publish or edit its release until `release.yml` has published it. An admin can still edit or delete a ruleset ([ADR 0053](docs/adr/0053-deployment-artefact.md), D2) |
| Two slow connections stop the API unless what stands in front of Pulse takes requests and answers whole | each of `api`'s two processes waits for its client, so slow ones, on purpose or not, hold them all until gunicorn replaces a process silent for 60 s; checks and alerts go on. v0.2.0 has it too. Pulse ships nothing against it and does not notice when it is missing: the operator's proxy must hold slow clients and limit connections, and docs/DEPLOY.md, _What must stand in front of Pulse_, has the check. Accepted before v1.0.0, to be settled for v1.0.0 ([ADR 0053](docs/adr/0053-deployment-artefact.md), D6 as amended 2026-12-28) |
| A host's digests rest on GitHub | `deploy/release` trusts GitHub's TLS, immutable releases (a repository setting: turned off, the asset becomes editable) and the checkout's `origin`. Only an admin, or the deploy key a release gets once it is approved, can create a `v*` tag (a ruleset, which an admin can edit or delete), so nobody else can start a release. But once that tag exists, anyone with write access can publish or edit its release until `release.yml` has published it: with digests of their choosing, and for as long as a failed run stays failed. Signing and an admission policy wait for acksession's registry ([ADR 0053](docs/adr/0053-deployment-artefact.md), amended 2026-12-18) |
| A stolen access token of a password login can do a sensitive action | for what is left of its 5 minutes it counts as a recent password: it can log its owner out everywhere or end their other sessions. After that, and from a refresh at any time, it can end only its own session. A stolen access token works until it expires (15 minutes by default) or its session is ended |
| A stolen access token less than 5 minutes after its owner's password can add a receiver of alerts | an admin's token from a password login counts as a recent password until then: it can make, restore or switch back on a destination, or give one a new URL. After that, or from a refresh, each of those answers `reauth_required` ([ADR 0046](docs/adr/0046-destinations.md)) |
| A stolen refresh token works until someone acts | until its owner next refreshes (the session then ends for both), ends that session (`DELETE /me/sessions/<id>`), or the session's end, 30 days after the login |
| Someone failing on a known email delays its owner's login | 10 wrong passwords a minute on it keep every ordinary login on it waiting, the owner's too, for as long as they keep failing. Open sessions keep working and can still confirm the password. An owner with no open session left asks the operator, who verifies them and issues a recovery proof (_An owner kept out by a flood_, above). A password reset by email does not help: the new password meets the same count. There is no remembered-device credential; [ADR 0016](docs/adr/0016-rate-limiting.md) says when each is due |
| Whoever can run commands in the `api` container can issue a recovery proof | that is a host administrator, who already holds the database. The proof still needs the person's password. The `issued_by` and `ran_by` the proof's row keeps are what the operator typed and the host's login, kept 30 days past the proof's end: the host's own audit trail is the authority. Issuing and ending a proof also write an operator event, with the same two names and the proof's id, which outlives the row ([ADR 0044](docs/adr/0044-audit-log.md)) |
| Whoever can run commands in the `api` container can reset a second factor | that is a host administrator, who already holds the database. A reset is what someone holding only a stolen password would ask for, so `make mfa-reset` waits for acksession's identity check (docs/OPERATIONS.md, _Resetting someone's second factor_); the person is mailed when Pulse sends mail, every session of theirs ends, and the operator event `mfa.reset` keeps the operator's name and login ([ADR 0044](docs/adr/0044-audit-log.md), [ADR 0056](docs/adr/0056-mfa.md)) |
| A first second factor is as strong as the password | whoever holds the password and logs in can set up their own authenticator app on an account that has none, and is then the one who holds its factor ([ADR 0056](docs/adr/0056-mfa.md)) |
| The password and one recovery code move a second factor | whoever holds both (a leaked sheet) can move the account's factor to their own phone, and the owner's app stops working; the account is mailed, its other sessions must prove the new factor, and the owner asks for `make mfa-reset`. The same two already let them log in and act ([ADR 0056](docs/adr/0056-mfa.md), Q1) |
| An owner's or admin's API key acts without a second factor | making the key needs a proven session; after that the key alone does what its role allows, until it is revoked or expires ([ADR 0056](docs/adr/0056-mfa.md), Known limits) |
| Someone holding a password can spend its account's wrong-code count | ten wrong codes an hour through `/reauth` keep the account's owner from proving a factor for the rest of the hour, and they can do it again each hour (ADR 0056, D5) |
| Wrong codes are counted in a fixed hour | up to twice the count, 20 by default, across an hour's edge |
| Any valid token can read its owner's activity | someone holding a stolen session, refreshed or not, sees the addresses the owner logged in from until that session ends |
| Account events are kept 90 days, and anyone can add some | `login_failed`, which anyone can cause on a known email, up to 10 a minute (14,400 a day), and `reauth_failed`, up to 10 a minute per session a thief holds, pile up in the owner's activity until the daily deletion takes them at 90 days |
| An event's `request_id` is the client's if it sent one | it helps find the request in the logs; it proves nothing about who sent it |
| A wrong password on an existing account takes a little longer | the `login_failed` insert, about 2 ms next to argon2 (measured: 43.8 against 41.6 ms); `/signup`'s 409 already tells who has an account |
| A session's label is what its client sent | the User-Agent is the client's word, so a thief can name a session after the owner's own device; a session's `created_at` and `last_used_at` are Pulse's |
| No API call deletes or deactivates an account | an operator deactivates one with `make deactivate-user`: its sessions end, nobody logs in to it and it leaves every organization. No undo, and the row and its email are kept; deleting an account comes later ([ADR 0014](docs/adr/0014-ownership.md), amended 2026-12-26) |
| A person who left keeps what they copied | an API key they made or read at its creation works until it is revoked or expires, since a key belongs to its organization or team; so do secrets in monitor URLs. Whoever removes someone checks `GET /t/<slug>/api-keys/` ([ADR 0014](docs/adr/0014-ownership.md), amended 2026-12-26) |
| A client that refreshes twice at once logs itself out | strict reuse detection cannot tell that from a theft; clients must refresh one at a time ([ADR 0030](docs/adr/0030-sessions.md)) |
| Signup answers 409 for a registered email | it reveals who has an account. Hiding that needs email verification |
| An invite's token is the only proof | whoever holds the token and controls an account with the invite's email joins; nothing verifies that the invitee owns the email. The inviter carries the token to the person, and a token sent where others read it (a shared channel) can be used by them with that email ([ADR 0040](docs/adr/0040-invites-without-email.md)) |
| Used, revoked and expired invites are kept | each keeps the invitee's email until the organization is deleted; the record of who invited whom is now the audit log, and deleting old invite rows is ticket 61's |
| After a full restore, an invite revoked since the dump works again | until it expires, at most 7 days after it was made; the runbook's A7 tells owners to check their pending invites ([ADR 0029](docs/adr/0029-backups.md), amended 2026-12-03) |
| Nothing caps the invites of an organization | an owner or admin can make as many as the request limit of their address allows; no email is sent, so it costs only rows |
| The ids on the public status page are sequential | they hint at how much an organization has beside what the page shows, never which monitor or why. They are fields of the public API, so another kind of id is a breaking change ([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)) |
| Signup answers 409 for a taken slug | it reveals that an organization exists. Slugs are not secret anyway: every organization's status page is public |
| A slug changes hands once its purged organization's hold is over (`PULSE_SLUG_REUSE_DAYS`), and the API is addressed by slug | a person in an old `acme` and in a new one, with a script that kept only the slug, acts on the new one: not unauthorized (access is the caller's membership), but the wrong target. `GET /t/<slug>/` answers `organization_id`, and the README tells script authors to keep it and compare it before acting. Addresses by public id are later ([ADR 0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md)) |
| `PULSE_SIGNUP=open` lets anyone sign up, and every signup creates a schema that stays | closed is the default and the value in both `.env` templates; an operator who opens it gets public registration with no email verification, bounded only by 5 signups a minute per address; each one adds to the catalog, to `migrate_all` and to beat's tick, whose budget lasts to about 750 idle organizations. Email verification and limits on new organizations come before public registration ([ADR 0049](docs/adr/0049-closed-signup-and-operator-created-organizations.md), "When to revisit") |
| An organization the operator creates has no owner until its invitation is accepted | its token is handed over by the operator until invitations go by email (ticket 56); anyone holding it within its 7 days becomes the owner, as with any invite. The owned-organizations limit is not checked at that acceptance until ticket 59 |
| Whoever can run commands in the `api` container can create organizations and drop one nobody joined | that is a host administrator, who already holds the database; each act writes an operator event with the name and login ([ADR 0049](docs/adr/0049-closed-signup-and-operator-created-organizations.md)) |
| A well-formed but unknown slug is looked up every time, before any rate limit | each such request costs a query; a rate limit on unknown slugs is later work |
| A tenant row's membership id has no database constraint | Postgres would accept a dangling or foreign id; only the services refuse one ([ADR 0026](docs/adr/0026-schema-per-tenant.md)) |
| A stolen owner's token can delete the organization | within 5 minutes of the owner's password and second factor, the token counts as both: `DELETE /t/<slug>/` answers 202, and every member loses access. Nothing is erased until `purge_after` (`PULSE_GRACE_DAYS`), and the owner restores it with their own login; the audit entry and the operator event name the account ([ADR 0061](docs/adr/0061-deleted-organizations.md)) |
| Whoever can run commands in the `api` container can restore a deleted organization | that is a host administrator, who already holds the database: the command is a tool, not a security boundary. No role of Pulse gives it, whoever asks is checked by acksession before it runs, and it works only within `purge_after` and only for the deletion it names. Each confirmed run, refused or failed too, writes an operator event with its reason, except one killed and one that cannot reach the database, which leaves a line on the operator's terminal only; the name, the login and the run's id in it are what was given, not verified: the host's own audit trail is the authority ([ADR 0061](docs/adr/0061-deleted-organizations.md), amended 2026-12-26) |
| The owner keeps a restored organization, whoever asked for the restore | the operator's restore changes no role. An owner who left the customer but can still log in reads everything, can delete it again or transfer it, and no command takes that away: the runbook has the operator ask about them first. One who cannot log in leaves nobody to delete or transfer it. Moving ownership without its owner is not built, and needs its own way of checking who asks ([ADR 0061](docs/adr/0061-deleted-organizations.md), amended 2026-12-26) |
| Deleting an organization is not erasing it until its purge | everything in its schema stays in the database until `purge_after` (30 days after the deletion by default, `PULSE_GRACE_DAYS`), and in backups until they expire after the purge (`PULSE_BACKUP_KEEP_DAYS`, the off-site retention); its slug stays taken through the hold after the purge (`PULSE_SLUG_REUSE_DAYS`), so sign-up's 409 tells that it existed; after the release, addresses built on the slug show its next holder. An operator's hold (`make hold-slug`) keeps a slug for ever, and `make slug-holds` lists it with its organization's public id: the operator log and that list say the name once existed, and `organization.purged` keeps the slug in the operator log after its release (ADR 0059, Parts 3 and 4) |
| Deleting a monitor is not erasing it at once | its URL, checks and incidents stay in the schema until the purge after `purge_after` (30 days after the deletion by default; later while the purge waits for its daily figures or a delivery in flight), and in backups until they are removed; its audit entries keep its name, its URL's origin and its assertions until audit retention (ticket 60; ADR 0059). Until `purge_after`, `GET /monitors/deleted/` returns its URL to every member and every key that may read monitors. A token in a URL is rotated, not deleted with the monitor ([ADR 0048](docs/adr/0048-soft-deleted-monitors.md)) |
| After a rollback to v0.2.0, sign-up is open and no second factor is asked | that release knows neither `PULSE_SIGNUP` nor a second factor, nor the addresses refused since, and serves deleted organizations; the upgrade notes list what goes and what the operator's proxy must refuse before that release can be reached, or that public access stops meanwhile ([docs/upgrade/from-v0.2.0.md](docs/upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away)) |
| Under the previous release, a deleted public monitor is on the status page | during a roll or after a rollback: that release does not know `deleted_at`, so it lists the monitor as live, on the status page too. It never claims it, but a member can still check it now, open an incident by hand or change its interval, which checks it again. Such an incident opens and its `opened` alert goes out; this release never evaluates a deleted monitor, so once it runs again that incident stays open with no closing alert (ADR 0048) |
| A token in a monitor URL's query string is accepted | whoever reads the monitor reads it: every member of the organization. The `url` description warns against it; credentials in write-only fields come with authenticated checks ([ADR 0036](docs/adr/0036-visibility-inside-an-organization.md)) |
| Redirects are not followed | a monitor of a URL that redirects records the 3xx. Following them safely means judging every hop; see [ADR 0015](docs/adr/0015-ssrf-guard.md) |
| Creating a monitor for an internal name answers 400, an unknown name 201 | the difference tells a user which internal names resolve; the body is judged before the role, so a member whose role refuses the change learns it too, from a `POST` or a `PATCH` |
| An allow-listed hostname is trusted on any private address | whoever controls DNS for `flaky` or `shop` inside the network chooses which private address those checks go to, except a cloud's own services and Pulse's Postgres and Redis ([ADR 0071](docs/adr/0071-addresses-no-allow-list-opens.md)). The same holds for `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`, and nothing stops an operator listing `api` there; the README warns against it until private hosts are granted per organization |
| An admin can make Pulse mail any address | an email destination takes any one address, unconfirmed; Pulse mails it a test as soon as the destination is made, and its alerts after, within the mail limits (`emails_per_hour`; the creation test is not counted against the test limits, so making destinations is bounded only by the API's throttle, [ADR 0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md)). Confirming addresses is in ADR 0046's "When to revisit" |
| Lookups can still slow the API a little | a new monitor's or destination's host is looked up in the request, within limits for each request, person and organization. Slow names can still cost the others some seconds a minute, and an organization's own members can keep its lookups waiting; while a "check now" hangs, even another organization's, a slow name cannot be saved ([ADR 0015](docs/adr/0015-ssrf-guard.md)) |
| One member can keep "check now" busy | one runs at a time by default in the whole installation, for up to a minute a call on a target that never answers, and the calls can follow each other; meanwhile the others get 429. So can the reliability reports of a large organization, for 20 s each ([ADR 0065](docs/adr/0065-reports-by-time.md), part 6). Scheduled checks go on, and so does the rest of the API while its other process is free: with the default of 2, a second slow request of another kind at the same moment makes it wait until one of them ends ([ADR 0010](docs/adr/0010-check-deadline.md)) |
| The allow-list is shared by every organization | a host on it can be probed by any organization's members; per-organization grants are not built. Production leaves it empty (`.env.production.example`) |
| `api` is allow-listed in development, by host and not by path | any user can point a monitor at any path of Pulse's own API from inside the network. The check carries no token, so it gets what an anonymous caller gets, and each one costs Pulse a request to itself. In production the self-watch needs it too; the production template leaves it out until per-organization grants exist. See [ADR 0015](docs/adr/0015-ssrf-guard.md) and [ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md) |
| The API's docs are public | anyone can list every route, its fields and its errors, as the repository already shows; building the schema costs CPU, bounded by the rate limit ([ADR 0028](docs/adr/0028-api-documentation.md)) |
| `/ready` is public | anyone can learn that Postgres or Redis is down, and each call opens a connection to both. The reason for a failure is logged, not returned |
| `/ready/pipeline` is public | anyone can learn that Pulse is not monitoring right now, the moment an attacker would like to know. Which part stopped needs the metrics token. Each API process reads the database at most every 10 s for it, whoever calls. The time an uncached answer takes grows with the number of organizations, one query each per signal, so a caller can roughly estimate how many there are ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md)) |
| Nothing outside Pulse watches it | a complete outage (host, network, Postgres, hosting account) silences every alert, and a stopped `scheduler`, `worker` or `deliveries` shows only to whoever polls `/ready/pipeline`, which nobody does yet. Choosing an outside monitor is acksession's decision (the owner's of 2026-12-10); until then this is an accepted risk (README, _What Pulse can and cannot detect about itself_) |
| One person with 3 organizations can fail `delivering` | its webhook rule takes 3 organizations for 3 actors: with `PULSE_SIGNUP=open`, or a customer holding 3 organizations, webhooks to a closed port in each fail it on an installation where no webhook was sent in 15 minutes. Signup is closed by default; revisit when it is opened ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md), Known limits) |
| One organization can starve others' checks while `/ready/pipeline` stays `ok` | a member's monitors, as many as they like, at 10 s intervals against targets that answer slowly, can fill every worker process up to a check's 75 s time limit; other organizations' checks then wait or expire unrun, and their monitors turn `unknown`. `checking` sees the checks end, so it stays `ok`: the status pages show it, the signal does not. No limit on monitors per organization exists yet ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md), _When to revisit_) |
| Audit entries and operator events can be changed or deleted by anyone with database access, and are kept without end | the log is as trustworthy as the database's access; emails and the origins of monitor URLs in it stay until the organization is deleted (operator events: for good). An append-only trigger and retention are ticket 60's ([ADR 0044](docs/adr/0044-audit-log.md)) |
| Nobody reads audit entries through the API | an operator reads them with SQL (`make psql`) and operator events with `make operator-log`, until ticket 60 serves them with their visibility rules |
| A whole-database restore rewinds the operator log to the dump | the events written after the dump are lost with the database; `restore-tenant` and its undo write their own event ([ADR 0029](docs/adr/0029-backups.md), amended 2026-12-10) |
| Changes made with SQL or outside the services write no audit entry | a change made in the database shell, or the people and team `seed_demo` writes directly, leave no trace in the log ([ADR 0044](docs/adr/0044-audit-log.md), _When to revisit_) |
| What a leaked API key read can be pushed out of the log | `api`'s log keeps its newest 100 MB, and refused requests write to it too, whoever sends them: less than 1 KB each (a 500, with its traceback, 4 to 5 KB), but without a limit on their number, so a flood can replace it all within a minute. What the key changed stays, as audit entries. A host that needs the reads sends its logs to a store (docs/OPERATIONS.md, _How long logs are kept_); a record of each key's use in Postgres is not built ([ADR 0017](docs/adr/0017-json-logs-and-request-ids.md), _What an anonymous request can write_) |
| A caller chooses its own request id | two requests can share one, and a caller can make its lines, and its audit entries, look like part of another request's. Only ids of 1 to 64 characters from `[A-Za-z0-9._-]` are accepted |
| The fixed window resets on the minute | 5 attempts at :59 and 5 at :00 are all allowed: twice the limit across a boundary |
| Limits are per address, and wrong passwords per email and per session | users behind one NAT share a count; an attacker with many addresses gets many counts on the API, but 10 wrong passwords a minute at `/login` on any one email, plus 10 a minute at `/reauth` on each session they hold |
| No lockout per account | see below |
| An API key is not bound to an address and need not expire | a leaked key works from anywhere until it is revoked; `expires_in_days: null` makes one that never ends. Binding keys to addresses, and requiring an expiry, are later ([ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)) |
| No rotation endpoint, and no scoped keys | rotating a key is four steps a person follows (README); a key holds a whole role, not a list of actions. Both are in ADR 0039's "When to revisit" |
| Wrong API keys are counted per address | a runner that shares its address with someone sending bad keys gets 429 on its own keys for as long as that goes on; an attacker with many addresses gets 10 lookups a minute from each |
| A restore brings back API keys revoked since the dump | until they are revoked again; docs/RESTORE.md says how |
| The rate limiter needs Redis | with Redis down the API answers 500 rather than run unlimited |
| HTTPS is the proxy's job | with `PULSE_HTTPS` on, Pulse believes `X-Forwarded-Proto`, and with `PULSE_NUM_PROXIES` above 0, `X-Forwarded-For`, from whoever reaches the api. Only the proxy should: the api is published on the host's loopback (`127.0.0.1:8100`). A different publish, any container on `pulse_edge` other than the proxy, any container outside Pulse's own on `pulse_default` (or, in development, `pulse-targets`), or a machine on the host's network segment while Docker Engine is older than 28.3.3 (before 28.0.0 by design; 28.2.0 to 28.3.2 after a firewalld reload, CVE-2025-54388) can claim HTTPS and any client address, and so escape the rate limits per address. docs/DEPLOY.md, _TLS in front of Pulse_, gives the engine floor and a firewall rule for older engines ([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md)). On a release host api and worker are off `pulse-targets`. Pulse ships no proxy: that the operator's replaces a client's own `X-Forwarded-Proto`, and puts the address it sees after a client's own `X-Forwarded-For`, is theirs to check (docs/DEPLOY.md, _What must stand in front of Pulse_). CI's `compose` job proves Pulse's half through the login limit: the client's entry is not believed ([ADR 0053](docs/adr/0053-deployment-artefact.md)) |
| HSTS without `includeSubDomains` or `preload` | a first visit over plain HTTP to another subdomain is not covered, and Pulse is not on browsers' preload list. Both wait for Pulse's own host name ([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md), _When to revisit_) |
| Redis keeps its queue on disk | the `redisdata` volume holds queued and retrying tasks (ids, not data), the locks and the cache, which holds public status pages; whoever reads the host's volumes reads them, as `pgdata` is read |
| Dumps are not encrypted on the server | whoever reads the `backups` volume, or a copy made by hand with `make backup-export`, reads every organization's data and password hashes; the off-site copies are encrypted, but the server holds their password ([ADR 0052](docs/adr/0052-offsite-backups.md)) |
| The off-site copies' immutability is the storage's | Pulse cannot see how the storage the operator chose is set up: versioning and Object Lock on a bucket, `--append-only` on a rest-server; an SSH server's account can delete. Checking the storage in use is a handover task (docs/RESTORE.md, _To do at handover_), not done yet. Objects hidden behind delete markers are recovered by hand with the provider's tools |
| Until ticket 39, only Docker's health shows an off-site failure | nobody is paged when copies fail or go stale; an unreachable storage shows about 18 minutes late (restic retries for 15 minutes, and 0.20 has no option to shorten it) |
| A snapshot dated in the future moves retention's reference | `--keep-within` counts from the newest copy: a skewed clock, or whoever holds the server (and so the password), can make good copies be forgotten early |
| A dump keeps purged or deleted data for `PULSE_BACKUP_KEEP_DAYS` | data removed from the database stays in the dumps until they are removed: up to one interval longer, since the newest dump at least that old is kept |
| A dump is accepted by its name, `<POSTGRES_DB>-<time>.dump` | a dump of another stack with the same `POSTGRES_DB` brought in with `make backup-import` would be restored, with that stack's data and accounts; `make restore-check` names its organizations first (ADR 0029, amended 2026-12-01) |
| The release's SBOM and provenance are not signed | they say what is in the image and how it was built, but anyone who can push to the package can replace them with the image; signing comes with the registry move or acksession's requirements ([ADR 0043](docs/adr/0043-supply-chain-checks.md)) |
| Only fixable High and Critical fail the image scan | a High with no fix yet, and everything Medium and below, ships; Dependabot's digest PRs bring fixes when the base image has them, a week after the new digest (sooner by hand) |
| Some images are not scanned, and upstream ones only weekly | the catcher, flaky and shop images (local targets) and Mailpit (in the `demo` profile only, never on a production host) are never scanned. The upstream Postgres and Redis images a production host runs are scanned every Monday, not on each change, and can carry fixable Highs Pulse cannot fix (on 2026-12-10 `postgres:16` had 35, on 2026-12-18 37): each Monday's run comments on the open `image-scan` issue until upstream ships a fix, and only those who watch the repository's issues are told ([ADR 0053](docs/adr/0053-deployment-artefact.md)) |
| The scan's issues are as public as the repository | they list known, published advisories against the images production runs, which anyone can also find by scanning the public images; nothing undisclosed reaches them, since Grype matches packages against published advisories. A private repository keeps them private |
| CI's service containers and the pre-commit hooks are pinned by tag | Dependabot does not update a workflow's service images; they run for one CI run. The hooks run on developers' machines |
| The scanner itself is fetched by tag | `anchore/scan-action` is pinned by commit, but downloads Grype v0.122.1 from GitHub when it runs; a tampered release could pass an image falsely. It runs with a read-only token and no secret, never in the publishing job ([ADR 0043](docs/adr/0043-supply-chain-checks.md)) |
| The SMTP relay is trusted | whoever controls the relay, or its DNS name inside the network, reads every message Pulse sends; the certificate check stops anyone in between, not the relay itself |
| One organization can fill the installation's mail minute | its 100 messages an hour are above the installation's 60 a minute, so a burst of one organization's alert mail holds back every organization's mail, password resets included, for up to a minute; one minute for everything is the choice of [ADR 0054](docs/adr/0054-delivery-per-destination.md), "Slack and email" |
| Mailpit's page has no login | whoever reaches 127.0.0.1:8025 on a development machine reads its mail; it is in the `demo` profile only, so a production host never runs it, and `mailpit` as the relay outside development is a warning at start (`pulse.W001`) |
| A relay's refusal may echo the address | Pulse replaces the recipient's full address and the password in what it logs, and the login where it stands alone as a word, not a part of any of them the relay rewrote |
| A password reset by email leaves API keys and a live recovery proof | keys the person made keep working (they belong to the organization); the proof works only with the new password ([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)) |
| A whole-database restore brings back passwords a reset replaced | a stolen password the owner reset works again; [docs/RESTORE.md](docs/RESTORE.md) A7 says to have those people reset again |
| An admin can make Pulse mail any address | an invite mails whoever the admin names: at most the organization's `emails_per_hour` (100) in all, resends included (they spend the same allowance; the resend count only bounds how often one invite is mailed, 3 an hour). The mail shows the organization's name as it was set, by the operator or, while sign-up is open, by whoever signed up, on one line so it adds no line of its own (ADR 0050) |
| An invite's mail can be lost | a worker killed mid-send or a broker outage at commit leaves it `queued` until someone resends it; `sent` means the relay took it, bounces are not seen |
| Anyone can spend an email's reset requests | each mails the account a link (at most `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` an hour, 3 by default), and the owner's own request later that hour mails nothing; their newest link still arrives |
| Reset mail shares the installation's mail minute with alerts | only accounts get mail, 3 an hour each by default: requests for 20 accounts from 12 client addresses fill the default 60 a minute, and alerts wait for the next minute ([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)) |
| Whoever reads the account's mailbox can reset its password | for 30 minutes after each request, as with any mailed link; the notice mail tells the owner, and every session ends so they notice too |
| Reset requests are counted in fixed windows | up to twice `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` (6 by default) for an email across an hour's edge, and twice the address limit across a minute's |
| Anyone can send Pulse's `User-Agent` | `Pulse-UptimeCheck` and `Pulse-Webhook` are public, fixed values: a service that opens something to them, or a firewall that skips its rules for them, does so for everyone. README and the API description say they are for filtering; a webhook is proven by its signature, a check by nothing Pulse sends ([ADR 0001](docs/adr/0001-shared-http-clients.md), amended 2026-12-28) |
| A captured webhook request can be replayed for a few minutes | the id, the time and the body are signed ([ADR 0074](docs/adr/0074-standard-webhooks.md)), so a receiver refuses it once the time is outside its window (5 minutes in the Standard Webhooks libraries), and before that drops it by its `webhook-id`. Pulse cannot make a receiver check either: one that skips the window accepts a replay for ever, and the libraries leave dropping repeats to the receiver |
| A receiver may get one notification twice | delivery is at least once: a worker killed after sending and before recording, or a lease taken over, sends again with the same `webhook-id`, by which receivers drop repeats ([ADR 0054](docs/adr/0054-delivery-per-destination.md)) |
| One installation key opens every organization's sealed secrets | whoever holds `PULSE_SECRETS_KEY` and a dump reads every webhook URL, webhook secret and Slack URL; a key per organization comes with a key management service ([ADR 0046](docs/adr/0046-destinations.md), _When to revisit_) |
| Losing every copy of `PULSE_SECRETS_KEY` loses the destinations' secrets | Pulse starts with a new key, but each webhook and Slack destination is entered again, and webhook receivers get new secrets (docs/CONFIGURATION.md, _The secrets key_) |
| GitHub enforces no review on `main` | a pull request with green checks and no review can be merged; only the rule in [AGENTS.md](AGENTS.md), _Git and pull requests_, stops it. The ruleset that requires the checks needs a public repository or a paid plan ([docs/HANDOVER.md](docs/HANDOVER.md#left-for-acksession)) |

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
further; neither is built. If you have no open session left, the operator can
verify you and issue a recovery proof that lets one login with your password past
the count.
