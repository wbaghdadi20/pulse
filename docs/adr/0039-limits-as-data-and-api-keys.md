# 39. Limits read through one function, and API keys for scripts

- Status: accepted, 2026-12-02. Decided by the owner, after a review of the
  open choices of the design (questions Q11 and Q12); open to the reviewer's
  comments in this pull request. API keys and the limits function, with
  defaults in code, built 2026-12-10 by "API keys for scripts": see "Built
  2026-12-10" below. Not built yet: "Quotas per organization", which stores
  values per organization, and "Rate limits per person and limits on new
  organizations", which counts people against the same organization ceiling;
  each records what it built and measured. The reviewer's review the same day changed no decision and added three
  rules for keys: failed attempts counted per address, a key as an actor with no
  membership, and no team deleted while it has keys.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  0.2 (Q11, Q12) and 9.1. Roles a key holds: [ADR 0035](0035-roles-in-two-scopes.md).
  Rate limiting today: [ADR 0016](0016-rate-limiting.md).

## Context

The only credential today is a person's login: a 15-minute access token and a
refresh token that works once ([ADR 0030](0030-sessions.md)). A script must keep
a person's password, or rotate refresh tokens itself, where two jobs refreshing
with one token is a reuse that ends the session. A script that logs in as a
person stops when that person leaves, and its changes look like theirs. The
ticket "API keys for scripts" plans keys that belong to the organization or one
team, hold one role of that scope, and go through the same role table as people.

Every limit is a number of its own feature: `PULSE_RATE_LIMIT_PER_MINUTE` (60 a
minute per client address, applied by `core.throttling.RateLimitThrottle`, the
default class, to every request); the planned quotas (50 monitors, no interval
under 30 s, stored per organization); the draft of API keys (50 keys a constant,
120 requests a minute a global setting); the planned organization ceiling for
people (10 times the per-person limit, a constant). Nothing reads them in one
place, so a later plan ("this customer may have 200 monitors and 500 requests a
minute") would mean finding every one.

Counting is `core.ratelimit.fixed_window(key, limit)`: the limit is passed on
each call, and the `ratelimit` cache has no schema prefix on purpose, so one
client has one count across organizations.

The draft of API keys had two faults:

- **Counters collide across organizations.** It counted under `apikey:<id>`.
  Keys live in each organization's schema, so ids start at 1 in every one, and
  the counters are not prefixed: Acme's key 1 and Globex's key 1 would share a
  count.
- **The per-address limit makes the per-key one unreachable.** The default
  throttle counts every request per address, 60 a minute, so a pipeline on one
  runner stops at 60 whatever its key allows.

And a key format is hard to change once keys are out: Pulse would accept two
formats for as long as one old key lives.

## Options

Kinds of keys:

| Kind | For | Now? |
| --- | --- | --- |
| **A service key of the organization or a team, one role of its scope** (chosen) | pipelines that must survive people leaving (Datadog service accounts, Stripe secret keys, Better Stack and UptimeRobot account keys) | now |
| Read-only | dashboards (UptimeRobot's read-only key) | now, as an organization key with the role `member` |
| Scoped: a list of actions per key | one integration with least privilege (Stripe restricted keys, Datadog scoped keys) | later |
| Personal access token, a person's rights | a person's own scripts (GitHub, Datadog application keys) | later: it dies with the person |
| Test and live | test data kept apart (Stripe) | not needed: a second organization |
| One monitor, one endpoint | a cron job's "I ran" ping | if heartbeat monitors come |

Different kinds need different rules: who creates them, the longest expiry,
their rate limit, what they may never do.

| Where those rules live | Gives | Costs |
| --- | --- | --- |
| In the code of each check (`if key.kind == ...`) | nothing to declare | spread like the role checks ADR 0035 gathered into one table |
| **One table, `KEY_RULES[kind]`, in `orgs/policy.py` next to the role tables; numbers read from the organization's limits** (chosen) | a second kind is a row, reviewed in one place; the per-cell test covers it | one more table, with one row today |

The format of a key:

| Option | Gives | Costs |
| --- | --- | --- |
| `pulse_<8 characters>_<43 base64url characters>` (the draft) | a prefix scanners can match; the 8 characters shown in the list | `-` and `_` inside the secret: a double click selects part of the key; a typo or a guess costs a database read |
| **`pulse_key_` and 46 base62 characters: 8 shown, 32 random, 6 a CRC32 checksum of everything before them** (chosen) | the word after `pulse_` names the kind, so later kinds get theirs (`pulse_pat_`, `pulse_ping_`); letters and digits only, selected whole by a double click; GitHub measured that a prefix brings scanners' false positives to about 0.5% and that a CRC32 checksum in the last characters "virtually eliminates false positives" offline; a mistyped or guessed key is refused before any database read; 32 base62 characters are about 190 random bits | the checksum is code to write and test; changing it later means two formats |
| A random string only | nothing to design | indistinguishable from any other token, for scanners and for Pulse |

How a request made with a key is counted:

| Option | Gives | Costs |
| --- | --- | --- |
| Per address, as every request today, plus per key (the draft) | nothing new for addresses | a runner stops at 60 a minute: the per-key limit is unreachable |
| Per key, and per organization; not per address (the first answer) | each key has its own count; an organization's people and keys share one ceiling, so many keys cannot multiply its share of the servers | one more counter per request made with a key; a key with a valid checksum but no match costs a lookup and, since DRF authenticates before it throttles, is counted nowhere |
| **The same, and failed attempts per address** (chosen; failures added after the reviewer's review) | the above, and the lookups of guessed keys are bounded, as wrong passwords are at `/login` | a runner that shares its address with someone sending bad keys is refused (429) while the failures go on, as colleagues behind one address share a count today |
| Per key only | one counter | an organization with 50 keys has 50 times the rate |

Where a limit's value comes from (question Q12):

| Option | Gives | Costs |
| --- | --- | --- |
| A constant or a setting in each feature, as drafted | nothing to build | one number per feature; per-customer values or a plan later mean finding and changing each |
| **One function, `limits_of(organization)`, with defaults in code now and values per organization later, read by every feature** (chosen) | a per-customer value, then a plan, are changes behind one function; callers never change; one error, `limit_reached` | one module, and every feature reads through it |
| A plans table now | ready for paid plans | a table, and rules, for customers nobody has |

Where a setting of an organization lives:

| Option | Gives | Costs |
| --- | --- | --- |
| **What the operator sets (quotas, rates, later a plan) on `public.organizations`, which the organization cannot change; what its admins choose (later an organization latency default) in the organization's schema** (chosen) | "what you are allowed" stays apart from "what you chose"; each new setting has an obvious home; an organization's own data never holds its limits | two places, by a rule to follow |
| Everything on `public.organizations` | one place | the organization's own choices away from the data they govern, and in the table every request reads |
| Everything in the organization's schema | travels with the organization's backups | the organization's admins, or a restore of an old dump, could change what the operator set |

What to provide now for paid or metered features later:

| Provision | Now? | Why |
| --- | --- | --- |
| Limits as data through `limits_of()`; one error `limit_reached` | **yes** | cheap now; later every hard-coded number must be found |
| Operator limits apart from organization settings | **yes, as a rule** | it decides where every later setting goes |
| One place that counts requests, knowing organization and actor | **yes** (keys need it) | metering is then one counter there |
| Usage records that exist (`check_hours`, alerts and deliveries, the audit log) | kept as they are | already per organization |
| An entitlement flag (`limits_of(org).allows("feature")`) | with the first gated feature | a flag with no feature is dead code |
| Retention per organization (7 and 91 days) | later | a classic difference between plans; pruning already runs per organization |
| Billing, invoices, a payment provider, trials, upgrades, a plans table, a usage table, a feature-flag service, a "limits" endpoint | **no** | nobody pays yet |

## Decision

Decided by the project owner on 2026-12-02 (Q11, Q12), with engineering choices:

- **`orgs/limits.py`**: `limits_of(organization) -> Limits`, a frozen
  dataclass, and `require_below(organization, name, current)`, which raises
  `LimitReached`, a 409 `{"detail", "code": "limit_reached", "limit", "value"}`.
  Every limit that can differ per organization is read through it, and no
  feature compares against a number of its own. Limits that protect Pulse as a
  whole or concern a person stay settings: the per-person request rate
  (`PULSE_RATE_LIMIT_PER_MINUTE`), the organizations one person may own, and
  the sign-up limits per address and per day; no plan would change them per
  organization.
  - "API keys for scripts" creates it with defaults in code:
    `max_api_keys` 50, `api_key_requests_per_minute` 120,
    `organization_requests_per_minute` 600. 120 is twice a person's 60 and
    enough for a dashboard reading 50 monitors a minute, far below what the
    providers allow; 50 keys is Datadog's default; 600 is ten people's 60, the
    organization ceiling "Rate limits per person" planned.
  - "Tags" reads its cap of 20 tags per monitor through it
    (`tags_per_monitor`), like any later cap (teams per organization).
  - "Quotas per organization" adds `max_monitors` (50) and `min_interval_s`
    (30), and stores values per organization as nullable columns of
    `public.organizations` (null: the default in code), for its two limits and
    the three above, set by the operator with `make limits`.
  - Plans, later, put a plan's values under the per-organization ones, behind
    the same function.
- **Operator limits live on `public.organizations`; what an organization's admins
  choose lives in its schema.** ARCHITECTURE.md states the rule.
- **One counting point**: the request throttle, which runs once per request
  after authentication and knows the organization and the actor (a person or a
  key). Metering later is one counter there. Request log lines carry the
  organization id and, for a key, the key's id and prefix. `core/ratelimit.py`
  does not change: the throttle passes the limit from `limits_of()`.
- **API keys**, one kind today, the service key:
  - It belongs to the organization (role `admin` or `member`) or to one team
    (`lead` or `member`) and goes through the role table like a person with
    that role; an organization key with `member` is the read-only key. The
    request's `Actor` ([ADR 0035](0035-roles-in-two-scopes.md)) carries the key
    instead of a membership: an organization key's role as its organization
    role, a team key's as its one team role with no organization role.
    `KEY_RULES[kind]` in `orgs/policy.py` holds, per kind, who creates it (the
    owner and admins), its longest expiry (365 days), the name of its rate
    limit, and the actions it may never take (`KEY_NEVER`: people, keys,
    ownership, anything that asks for a recent password). One row.
  - Format `pulse_key_` + 8 shown + 32 random + 6 checksum characters, all
    base62; the checksum, a CRC32 of everything before it, is checked before any
    database read, and a key that fails it is a 401 with no query.
  - A key that passes its checksum but matches no usable key (unknown, revoked,
    expired) counts one failure for the client address, under
    `badkey:<address>`, against `PULSE_WRONG_KEY_LIMIT_PER_MINUTE` (10, as
    wrong passwords); over it, a request with a key from that address answers
    429 before any lookup. Anyone can compute a CRC32, so the checksum alone
    does not bound the lookups. Only failures are counted per address; a
    working key never is.
  - Stored as the sha256 of the whole key, looked up by that hash, shown once,
    never logged, revocable, with an optional expiry.
  - Counted per key under `apikey:<organization id>:<key id>` against
    `api_key_requests_per_minute`, and per organization against
    `organization_requests_per_minute`, a count people share; a request made
    with a key is not counted per address. At most `max_api_keys` keys that are
    not revoked per organization.
  - A team that has keys that are neither revoked nor expired cannot be
    deleted (409, naming how many), as one that has monitors (ADR 0034); its
    ended keys are deleted with it. Revoking them with an audit entry instead
    was set aside: a pipeline would stop because a team was deleted, with
    nobody having chosen to stop it.
  - Rotation is documented, with no endpoint: create a new key, deploy it, wait
    until the old key's `last_used_at` stops moving, revoke the old one.
  - A gitleaks rule for `pulse_key_` and its 46 characters, in pre-commit and
    CI, so a key committed by mistake is caught before it is pushed.
- **Deferred**: scoped keys, personal access tokens, a rotation endpoint, keys
  managed by a team's lead, usage tables, plans, a lower limit for "check now"
  (which makes an outgoing request per call), an entitlement flag.

Why, in plain words. Limits as data cost one small module now and save a hunt
through every feature later, and keeping the operator's limits apart from the
organization's choices decides where every later setting goes. The key format
is the one part that cannot be changed cheaply once keys are out, so it is
fixed before the first one is issued. Counting per key and per organization is
what makes the per-key limit real and keeps one organization's keys from taking
the servers. Example: Acme's ERP pipeline runs on one CI runner and makes 100
requests a minute with its team key. Counted per address it would stop at 60;
counted per key it has 120, and Acme's people and keys together stop at 600.
Globex's key 1 has its own counter. A developer who pastes the key into a commit
is stopped by gitleaks; one who mistypes it gets a 401 without a database read.

## Consequences

- Every feature with a limit that can differ per organization reads it through
  `limits_of()`; a reviewer refuses a new constant used as such a limit.
- Until "Quotas per organization", every organization has the defaults in code;
  changing one organization's limit waits for it.
- A request made with a key costs two counters (the key, the organization)
  instead of one per address; a person's request, once "Rate limits per person"
  is built, costs the same two (the person, the organization).
- The organization ceiling is shared: a busy pipeline can slow the organization's
  people, and the 429 says which limit was reached.
- Keys never share a counter across organizations.
- A key with a bad checksum costs no query; a leaked one is recognisable by
  scanners by its prefix. Guessed keys with a valid checksum cost one lookup
  each, 10 a minute per address at most.
- Rotation relies on people following the README; nothing stops revoking a key
  still in use, but `last_used_at` shows it.

## When to revisit

- **Keys asked for per person** (scripts that should act with a person's
  rights): personal access tokens, `pulse_pat_`, a second row of `KEY_RULES`.
- **Per-key permissions asked for**, or an admin key created where a narrower
  one would do: scoped keys.
- **Leads ask admins for team keys every week**: keys managed by leads for their
  team.
- **A real pipeline reaches 120 a minute** (429s per key in the logs, more than
  once a week): raise that organization's value; if many do, the default.
- **Keys revoked while still in use** (a 401 on a key revoked in the last hour,
  more than once a month): a rotation endpoint with an overlap.
- **"Check now" used in floods** (one key or person over 60 checks now a minute):
  a lower limit for it, in `limits_of()`.
- **The first paying customer, or the first limit the operator does not want to
  raise by hand**: plans behind `limits_of()`, then an entitlement flag with the
  first gated feature.

## Built 2026-12-10 ("API keys for scripts")

What was built where it differs from the decision above or adds to it. The rest
was built as decided.

- **`core/ratelimit.py` gained `peek(key, limit)`**, which reads a minute's count
  without adding to it; `fixed_window` did not change. A well-formed key is
  checked against `badkey:<address>` with `peek` before the lookup, and only a
  lookup that finds no usable key counts a failure. Counting first and giving
  back on success, as `/login` does, would cost two writes on every key request
  and refuse a runner whose valid requests in flight briefly passed 10. The cost
  of `peek`: failures sent at once can pass 10 by the requests in flight between
  the read and the count ([ADR 0016](0016-rate-limiting.md), built 2026-12-10).
- **A key's 429 names the limit reached**: `limit` is
  `api_key_requests_per_minute` or `organization_requests_per_minute`, next to
  `detail`, with `Retry-After`. The 429 of an address over its failures has no
  `limit`: it is a setting, not the organization's.
- **The action is `MANAGE_API_KEYS`** (organization scope: the owner and
  admins), for creating, listing and revoking alike: a key cannot list keys
  either.
- **What a key never does (`KEY_NEVER`)**: reading or changing the
  organization's people (`SEE_MEMBERS`, the invites, `SET_ADMIN`, the people of
  teams), managing keys, and the actions that ask for a recent password
  (`INVITE_ADMIN`, `SET_ADMIN`). `SEE_MEMBERS` is in it by the coordinator's
  decision (2026-12-10), confirmed by the owner on 2026-12-10: API keys never read
  the member list or people's emails (the member list with roles is the admins'
  view, and a leaked admin key should not hand it over). The transfer of ownership (`TRANSFER_OWNERSHIP`) and naming a
  monitor's contact by membership id (`NAME_CONTACT_BY_ID`, which reads a member's
  email like the member list), both built alongside, are in it too; a key may
  still set a contact by email, as a lead may (`SET_CONTACT`). Following the
  same decision, a key reads people only as membership ids: a team's `leads` and
  `roster` and a monitor's `contact` give `email` null to a key, in the same
  shape a person gets, where `email` was already null for an account that is
  gone. Leads and rosters come to a key in membership id order: the order of
  emails is something of the emails. A shape of its own for keys (no `email` field) was set aside: two
  schemas for every monitor and team answer, for no field a client could use.
  The serializer decides from the request in its context and shows no email
  without one, so a view that forgets the request fails closed.
  `require` raises `KeyNotAllowed` (403 `key_not_allowed`)
  before `RoleNotAllowed`, so a key is told that no role would help. A test
  holds that every route asking for a recent password checks an action of
  `KEY_NEVER`.
- **An organization `admin` key may delete a team**, as the ticket reads:
  `delete_team` takes the `Actor`, and its log line names the key.
- **Keys that are expired but not revoked count toward the 50**, as the ticket
  reads: an admin revokes an expired key to make room.
  The team delete counts only keys neither revoked nor expired.
- **Creating a team key locks the team row `FOR NO KEY UPDATE`**, as adding a
  team member does; Django has no `FOR SHARE`, and the organization row, locked
  first, already orders a creation and a team delete.
- **Key management answers 403 before the body and the 404**, as the invites
  do: whether a key id or a team id exists is for those who may manage keys to
  learn.
- **`GET /t/<slug>/` answers a key**: the same body, with `role` the key's
  organization role, null for a team key, and `teams` its one team with its
  role there, or `[]`. A script can check `organization_id` before acting, as a
  person's can.
- **The queries of a request made with a key**: a key failing its format or
  checksum, none. A well-formed one: the lookup by sha256 among usable keys
  (unique index), then the organization's row, read now (`orgs.lookup.serving`),
  and, only when the lookup says it is due, an `UPDATE` of `last_used_at`, at
  most once a minute. Then the counters in the `ratelimit` cache, before
  permissions: the failure read, the key's and the organization's.
- **Two counting points, not one** (changed 2026-12-10, after this PR's security
  review, by the coordinator's decision, not the owner's): a person's request is
  counted in the throttle; a key's when it is authenticated
  (`apikeys.services.count_request`), before permissions, because in the
  throttle, after permissions (DRF's order), a key's refused requests counted
  nowhere: its 403s, 404s and 400s, so a key looping on a refused route had no
  ceiling. Every request of a usable key counts, refused ones included. Metering
  later reads both. The limits still come from `limits_of()`.
- **Keys that end are kept 90 days, then deleted** by `delete_ended_keys`, daily
  at 03:15 UTC in every organization.
- **A restore brings back keys revoked since the dump**: a key lives in its
  organization's schema, so restoring that schema restores the key as it was.
  docs/RESTORE.md says how to revoke them again; SECURITY.md lists it.
- **Not built**: the contract's `key_by_id` read function; revoking does its own
  404 in one conditional `UPDATE`.

When to revisit, beyond the list above: **restores of a single organization
become routine** (more than one a quarter), or a revoked key is seen working
after a restore: keep revocations in `public`, or revoke again from the logs in
the restore itself.

## Amended 2026-12-10: keys in the audit log

Creating and revoking a key are audited (name, prefix, team, role, expiry,
revocation; never the hash), and a change made with a key names it as
`key:<prefix>`, with the key's role (a team key records `member` and its team
role) ([ADR 0044](0044-audit-log.md)).

## Amended 2026-12-14: keys never manage destinations

`manage_destinations` joins `KEY_NEVER`: a key of any role gets `403`
`key_not_allowed` on every destination route, the lists included. A destination
holds a URL Pulse will call with the organization's alerts; letting a leaked key
read or move it gives that key every future alert. Why, the options and when to
revisit: [ADR 0046](0046-destinations.md), "Whether an API key may manage
destinations".

## Amended 2026-12-26: nor alert routes

`manage_routes` joins `KEY_NEVER` for the same reason: a leaked key could send an
organization's alerts away from whoever is on call ([ADR 0070](0070-alert-routes.md)).
