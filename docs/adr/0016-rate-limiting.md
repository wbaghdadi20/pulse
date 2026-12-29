# 16. A fixed-window rate limit, counted in Redis, applied by DRF throttles

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"),
  2026-11-27 (Password check, guessing limits, activity), 2026-12-01 (Review
  follow-ups), 2026-12-10 (Operator-issued recovery), 2026-12-15 (A second
  factor's codes) and 2026-12-26 (without Redis, ADR 0067); a change accepted
  2026-12-02 (limits read through one function, and API keys counted per key and
  per organization, ADR 0039), built 2026-12-10 ("API keys for scripts")
- Date: 2026-11-12 (D8)

## Context

`/login` answered about 1,300 password guesses a minute from one laptop
(SECURITY.md, attack 4), and nothing capped how often a client could call the
rest of the API, each call of "check now" being an outgoing request.

## Options for where

1. **A reverse proxy** (nginx `limit_req`). Refuses before a request reaches
   Python. The right place in production; this stack has no proxy.
2. **Django middleware.** Sees every request, including non-DRF views. A stricter
   limit for `/login` means matching paths by hand.
3. **DRF throttle classes** (chosen). Set per view, called by DRF on every
   request, and a refusal becomes 429 with `Retry-After` without more code.

## Options for the algorithm

1. **DRF's built-in throttles.** They keep a list of timestamps per client in the
   cache: read it, check it, write it back. Two requests arriving together both
   read the old list, and both pass.
2. **Fixed window** (chosen): one counter per client per clock minute, incremented
   atomically. Simple, one key per client. Allows up to twice the limit across a
   minute boundary.
3. **Sliding window counter.** Weighs the previous minute's count, which smooths
   the boundary. Two keys and some arithmetic.
4. **Token bucket.** Allows short bursts and a steady rate. Needs the read and
   the update to be one atomic step: a Lua script.

## Options for the store

1. **`clients.redis_client()` directly.** Every API test would then need a real
   Redis, shared between parallel test workers.
2. **Django's cache framework** (chosen). In production it is the same Redis:
   `add` is `SET NX EX`, and `incr` is `EXISTS`, then `INCRBY`. In tests it is the
   in-process cache the suite already uses, so the tests stay parallel-safe.

## Decision

- `core/ratelimit.py` holds the counting. A `Limiter` is any function
  `(key, limit) -> Decision(allowed, retry_after)`. `fixed_window` is the one that
  exists: key `rl:<scope>:<address>:<minute>`, created with a 60 s expiry on first
  use, then incremented.
- `core/throttling.py` holds two DRF throttles that are handed a limiter:
  `RateLimitThrottle` (`PULSE_RATE_LIMIT_PER_MINUTE`, default 60, DRF's default
  throttle) and `AuthRateThrottle` (`PULSE_AUTH_RATE_LIMIT_PER_MINUTE`, default 5,
  on `/login` and `/signup`, counted apart; since the amendment of 2026-11-27 on
  `/reauth` too).
- The client is DRF's `get_ident`. `NUM_PROXIES` is `PULSE_NUM_PROXIES`, default 0:
  `X-Forwarded-For` is ignored and the connection's address is used. DRF's own
  default believes the header.
- `/health` and `/status` are not limited. A health probe must never be told 429.
- All three settings are bounded by startup checks.

**To add another algorithm:** write a function with the `Limiter` signature and
set it as `limiter` on a throttle (or a subclass). Neither the throttle nor the
views change. `tests/core/test_rate_limit.py` swaps one in to show it.

## Consequences

- Across a minute boundary a client gets up to twice the limit: five attempts at
  :59 and five at :00. Over time the rate is still the limit.
- The limit is per address. Users behind one NAT share a count; an attacker with
  many addresses, or an IPv6 /64, gets many counts. (Since the amendment of
  2026-11-27, wrong passwords also count per email at `/login`, from every address
  together.)
- There is no lockout per account. It would stop guessing from many addresses,
  and it would let anyone who knows an email lock its owner out. (Since the
  amendment of 2026-11-27, wrong passwords are slowed per email at `/login` and
  per session at `/reauth`, and nothing is kept past the minute.)
- DRF runs throttles after authentication. A request without a valid token to a
  protected endpoint is refused with 401 and not counted. That refusal costs a
  signature check and no query.
- With Redis down the limits on guessing refuse with 503 and the others are counted in each
  process (since the amendment of 2026-12-26; before it, the API answered 500).
- The counters live in the cache database, so clearing the cache resets them.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

The default cache's keys now start with the organization's schema
([ADR 0026](0026-schema-per-tenant.md)). The counters use a cache alias of their
own, `ratelimit`, on the same Redis without that prefix: a client has one count
per minute however many organizations it calls.

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-11-27 (Password check, guessing limits, activity)

Many addresses could guess one account's password: each had its own count.

- `/reauth` counts with `/login` and `/signup` under
  `PULSE_AUTH_RATE_LIMIT_PER_MINUTE`, per address (`AuthRateThrottle`).
- **Wrong passwords on `/login` also count per email**, from every address
  together: `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE`, default 10, 1 to 60
  (`pulse.E013`). Over it, every login on that email is a 429 with `Retry-After`
  until the clock minute ends, the right password included.
- **Wrong passwords on `/reauth` count per session**, under the same number: the
  key is the token's `sid`. Over it, that session's `/reauth` is a 429 until the
  minute ends. They are not counted with `/login`'s (below).
- **Slow down, never lock.** Both counts are the same fixed window: nothing
  outlives the minute, so failures stop mattering a minute after they stop. The
  owner's open sessions are not touched.
- **Counted before the check, given back after a right one.** `fixed_window`
  increments the counter before the password is checked, and `give_back`
  decrements it when the password was right. Counting only after a failure would
  let attempts sent at once all read the same count and all be checked; with the
  increment first, at most the limit are, however many arrive together.
- **An unknown email counts the same**, and its 429 is the same: otherwise the
  limit would tell which emails have an account.
- **The email key holds no email**: `rl:email:<HMAC-SHA256 of the lowercased email
  with DJANGO_SECRET_KEY>:<minute>`. A plain sha256 of an email can be confirmed
  by hashing a guessed email; with the key, a copy of Redis says nothing about who
  was guessed at. Changing the key only restarts the counts. The session key,
  `rl:reauth:<sid>:<minute>`, names a session id, which is no secret on its own.
- The checks are in `accounts/services.py`, not throttles: a DRF throttle runs
  before the view and cannot know whether the password was right.

| Counting wrong passwords | Gives | Costs |
| --- | --- | --- |
| **Increment first, give back on a right password** | attempts at once cannot exceed the limit | a right password is counted until it is given back: more than 10 right logins of one email at the same instant can get a 429; Django's `incr` and `decr` are an `EXISTS` and an `INCRBY` each, so a counter can expire between the two: `fixed_window` then creates it again and counts from one, gives a counter at 1 its expiry again in case `INCRBY` made it, and `give_back` deletes a key of -1 that `INCRBY` made without expiry |
| Count failures only, after the check | one command | 100 guesses sent together from 100 addresses all pass a count of 0 |
| A lockout, or a growing delay kept past the minute | stops a slow guess | anyone can keep its owner out, for as long as they keep failing |

| What `/reauth`'s wrong passwords count against | Gives | Costs |
| --- | --- | --- |
| **The session (`sid`)** | no failure anywhere else, at `/login` or on another session, can stop the owner confirming the password on their own session | a thief holding a session gets 10 guesses a minute there, on top of the 10 of `/login` |
| The caller's email, with `/login`'s | 10 wrong passwords a minute in all, per account | anyone who knows the email and fails 10 times a minute at `/login` blocks the owner's `/reauth` and fresh login together, so the owner cannot end a thief's refreshed session for as long as it lasts (tried on the running stack) |
| The caller's email, apart from `/login`'s | a login flood no longer blocks `/reauth` | a thief flooding `/reauth` on their stolen session blocks the owner's `/reauth` too |

**A deviation from the ticket.** The ticket says "For `/reauth` the email is the
caller's": one count per email, shared with `/login`. That is the second row
above, and on the running stack it let a stranger keep the owner from ending a
thief's session. During 10 wrong `/login` passwords a minute on the email, from
two addresses (output of the earlier version of this work):

```
owner reauth (right pw) from phone: 429
owner new login: 429
owner tries to end thief's session: 403 reauth_required
thief keeps refreshing: 200
```

With the count per session, the same flood leaves the owner's `/reauth` working
(SECURITY.md, _4. Guessing passwords_, has the run). Cost: a thief holding a
session gets 10 guesses a minute on it, on top of `/login`'s 10 on the email. One
setting, `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE`, sets both counts (named
`PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE`, for the email alone, until 2026-12-01,
before any release had it); splitting it would be a second setting and its
startup check. To follow the
ticket instead: in `accounts/services.py`, `reauth` counts under
`_email_key(user.email)` rather than `_session_key(claims.session_id)`, and the
test of a login flood not blocking `/reauth` is turned around.

Known: someone who keeps failing at `/login` on a known email keeps every login on
it waiting, minute by minute, for as long as they go on; the owner's open sessions
keep working and can still confirm the password. Across a minute boundary up to
twice the limit are checked, as for the limit per address.

When to revisit:

- **The per-email limit of 10.** Signal: `login_failed` events on one email from
  many addresses for hours (a slow, distributed guess that 10 a minute still
  allows: 14,400 a day), or owners reporting logins that wait. The next step is
  a second, daily count per email, or a CAPTCHA after the minute's limit.
- **`/reauth` counted per session.** Signal: a thief using several stolen sessions
  of one person at once. Then add a count per person on top, apart from
  `/login`'s, so a login flood still cannot block it.
- **The HMAC key.** Signal: `DJANGO_SECRET_KEY` rotated often; each rotation only
  restarts the counts, which is harmless at a minute's window.

## Amended 2026-12-01 (Review follow-ups)

- **A counter that expires mid-count.** Django's `incr` and `decr` are an `EXISTS`,
  then an `INCRBY`. A request whose minute's counter expired between `add` and
  `incr` raised `ValueError`, a 500, on any throttled request; one that expired
  between `incr`'s own two steps came back as 1 with no expiry, and `give_back`
  could leave a key of -1 with no expiry. `fixed_window` now creates the counter
  again and counts from one, gives a counter at 1 its 60 seconds again (one more
  command per client and minute), and `give_back` deletes a key it took below
  zero (`tests/core/test_rate_limit.py`, against Redis).

| Counting safely when a counter can expire mid-count | Gives | Costs |
| --- | --- | --- |
| **Django's cache calls: create again on `ValueError`; delete a key taken below zero** | stays on the cache API, so the in-process test cache runs the same code | a request at the very end of a minute is counted in a counter that has just been made again, and so in no minute that is still read |
| A Lua script: `INCR` and `EXPIRE` in one step, `DECR` only if the key exists | one atomic step, nothing to repair | code that only Redis can run: the tests' in-process cache would need a second path, and the production one would be tested only against Redis |
- **The setting is `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE`**, as it limits wrong
  passwords per email and per session.

### Someone failing on an email keeps its owner out: still accepted

Ten wrong passwords a minute on an email, from two addresses, make every login on
it wait, the owner's right password too, for as long as they go on. An owner with
no open session left has no way in meanwhile: Pulse has no password reset.

| Letting the owner in during a flood | Gives | Costs |
| --- | --- | --- |
| **Nothing more: slow down, never lock (as before)** | at most 10 wrong passwords a minute on any email (20 across a minute boundary), however many addresses | the owner without an open session waits for the flood to stop |
| A count per email and address, and a right password from an address with no recent failures on the email skips the shared count | the owner's own address gets in | every attacker address also starts with no failures: with many addresses (an IPv6 /64 is 2^64) each gets its guess checked past the shared count, so nothing bounds guesses per email any more. The password must be checked to know it is right, so the guess is spent either way |
| An address that logged in on this email in the last N days skips the shared count | the owner's usual address gets in; no client change | an attacker behind the same address (an office, a carrier's shared NAT, a VPN exit) guesses past the shared count; a phone that changes address is not let in; a table of (email, address) logins to keep |
| A device token, given at a successful login and sent with later logins, that skips the per-email count | a device that logged in before gets in during a flood; an attacker has no such token | clients must keep and send it; one more secret to store hashed and to expire |
| A password reset, or an operator command that sets a password and ends the sessions | covers a forgotten or leaked password | **no help during a flood**: the owner still logs in through `/login`, whose count is taken before the password is checked, so the new password gets the 429 too |
| A way in that hands over a session without `/login`: a reset link that logs in, or an operator command that issues a session's tokens | the owner gets in whatever the flood | a second way to obtain a session, which must be as hard to abuse as a login: a single-use link that expires in minutes, outgoing mail, or an operator who checks who is asking |

OWASP's Authentication Cheat Sheet counts failures against the account rather
than the address, and lets the forgotten-password flow log the owner in while
an account is held. Here that is the last row, not the one before it: anything
that ends in `/login` meets the same count. Then the device token before public
signup. Neither is built here.

When to revisit: an owner reporting a login refused with 429 during someone
else's failures (`login_failed` events from addresses not theirs in the same
minutes). None of these is in the MVP; each has its own trigger:

- an operator command that, after checking who is asking, issues a one-time
  recovery proof or a session: built as a proof, "Amended 2026-12-10
  (Operator-issued recovery)" below;
- self-service recovery for someone who lost every device: before the API is
  reachable by outside users (signup already exists);
- a remembered-device credential that skips the per-email count: before public
  signup or outside users;
- a login address's history as a risk signal: only together with that
  credential, never as a way past the count on its own.

## Accepted 2026-12-02, built 2026-12-10: limits read through one function, and key requests counted per key and per organization ([ADR 0039](0039-limits-as-data-and-api-keys.md))

Built by "API keys for scripts". What holds now:

- **The default throttle is `orgs.throttling.RequestThrottle`.** A person's
  request is counted as before: per client address, `PULSE_RATE_LIMIT_PER_MINUTE`.
  A request made with an API key is counted when the key is authenticated (below),
  per key, under
  `apikey:<organization id>:<key id>` against `api_key_requests_per_minute`
  (120), then per organization, under `org:<organization id>` against
  `organization_requests_per_minute` (600), and never per address. Both values
  come from `orgs.limits.limits_of(organization)`, defaults in code until
  "Quotas per organization"; `fixed_window` takes them as it took the settings.
- **A key over its own limit costs its organization nothing**: the organization's
  counter is counted only once the key's has passed. A key under its limit whose
  organization is over gets the 429 and has counted one request of its own.
- **The 429 of a key request names the limit reached** in `limit`
  (`api_key_requests_per_minute` or `organization_requests_per_minute`), next to
  `detail`, with `Retry-After` as every 429.
- **Failed keys are counted per address**, under `badkey:<address>`, against
  `PULSE_WRONG_KEY_LIMIT_PER_MINUTE` (10, bounded 1 to 60 by `pulse.E016`). A
  key that fails its checksum costs nothing and counts nothing. A well-formed
  key is first checked with `core.ratelimit.peek`, which reads the minute's
  count without adding to it: at the limit, a 429 before any lookup. Only a
  lookup that finds no usable key counts one failure. A working key never
  counts here.
- **The counters keep no schema prefix**: `apikey:` and `org:` name the
  organization by its integer id, unique across organizations and never shown
  to a client; `badkey:` is per address, across organizations.
- **People are not yet counted against the organization's ceiling**: "Rate
  limits per person and limits on new organizations" adds them to the same
  `org:` counter.

| Checking a limit on failures before the attempt | Gives | Costs |
| --- | --- | --- |
| Count, then give back on success (`/login`'s pattern) | no new function | two writes on every key request; more than 10 valid requests in flight from one runner read briefly as failures and get a 429 |
| **`peek()`, then count only a failure** (chosen) | one read per key request; a working key is never refused for its address | failures sent at once can pass 10 by the requests in flight between the read and the count |

A usable key's request is counted when the key is authenticated
(`apikeys.services.count_request`), before permissions: its 403s, 404s and 400s
count against the key and the organization as its 200s do, and a key over a limit
gets 429 before any other answer. Counting it in the throttle, after permissions
(DRF's order), was the first version: a key looping on a refused route then had no
ceiling. A refused key (401) is counted only as a failure of its address.

When to revisit: as ADR 0039 says; and if failures sent in parallel are seen
well past the limit for one address (more than 20 `badkey` failures in one
minute in the logs), count before the lookup, with a script that counts and
compares in one step.

## Amended 2026-12-10 (Operator-issued recovery)

The first step named in "Someone failing on an email keeps its owner out" above:
during a flood of wrong passwords on an email, a person with no open session left
had no way in for as long as it lasted. A new password, or emptying the counter,
does not help: the next login meets the count a minute later.

| A way in during a flood | Gives | Costs |
| --- | --- | --- |
| **An operator-issued proof: with it and the password, one login skips the per-email count** | the person gets in through `/login`, password checked, while every ordinary login for the email keeps its 429; no mail, no client change | the operator must verify who is asking; a leaked proof gives 3 guesses past the per-email count, for 15 minutes |
| A command that prints a session's tokens | the simplest | a session with no password checked: whoever talks the operator into it is in |
| A reset email that logs in | self-service | outgoing mail, and a second way to obtain a session; Pulse sends no mail |
| A remembered-device credential | no operator | no help on a new device, which is the case here (a replaced laptop) |
| Keep it accepted | nothing to build | the person waits for the flood to stop |

Decided:

- `make recovery-proof EMAIL=<email> OPERATOR=<name>` (`manage.py
  issue_recovery_proof`) prints a proof of 256 random bits once; only its sha256
  is stored (`recovery_proofs`). It refuses an unknown email and an account whose
  password is unusable in the same words. A new proof ends the person's live one;
  `--end` (`make recovery-proof-end`) ends it without a new one. One live proof per
  person: the person's row is locked first, and a partial unique index holds it.
- `POST /login` with `recovery_proof`: the per-address limit (`AuthRateThrottle`)
  runs first as always; a live proof of that email then replaces the per-email
  count; the password is checked as always. The proof works once, for 15 minutes,
  for at most 3 passwords. Any other value (made up, another email's, expired,
  used, ended, used up) makes the request an ordinary login: same answers, counts
  and events.
- The proof is spent in the session's transaction, after the person's lock, as
  `issue` and `end` lock: one lock order, the person's row and then their proofs.
  A login whose claimed proof was spent or ended since its claim goes on as an
  ordinary login, so the proof works once.
- Who issued it is kept in the proof's row (`issued_by`, `ran_by`, `created_at`)
  until the row's deletion; the person's activity shows `recovery_issued` and
  `recovery_login`; the api log has an INFO line when it is used. The command's
  WARNING naming `operator` and `ran_by` goes to the operator's terminal, as
  `make end-sessions`' does: a command run with `docker compose exec` writes
  there, not to the api container's log. No record holds the proof or the email.
- Proofs are deleted a month after their end, daily at 03:10 UTC.

Attempts are claimed before the password is checked, as the per-email count is:

| Bounding a proof's attempts | Gives | Costs |
| --- | --- | --- |
| **Claim first: one `UPDATE ... attempts = attempts + 1 WHERE attempts < 3 ... RETURNING`, committed before the check** | at most 3 passwords checked however many requests arrive at once: Postgres checks `attempts < 3` again on the newest row after waiting for another claim's lock | a right password also uses an attempt; one raw statement |
| Read `attempts`, check, then increment | readable ORM | requests sent at once all read the same count and are all checked: a leaked proof gets as many guesses as requests |
| A Redis counter per proof | the same shape as the other limits | a second store to keep consistent with the row that says whether the proof is used |

Consequences: whoever can run commands in the `api` container can issue a proof,
and `issued_by` and `ran_by` are what they typed and the host's login (the host's
own audit trail is the authority); the row that names them is deleted 30 days after
the proof's end (the operator log keeps the act, amendment 2026-12-10); a request with the field runs one indexed statement more than one
without, which tells its sender only that it sent the field.

When to revisit:

- Public signup or outside users: self-service recovery, then the
  remembered-device credential (the triggers above).
- More than one `recovery_issued` a month across the installation: floods are
  common enough that the operator's step costs more than self-service recovery.
- A proof reported intercepted, or handed over through the channel the request came
  from: shorten its life, or send it only through a channel tied to the account.

## Amended 2026-12-10: audit recording

Issuing and ending a recovery proof now also write an operator event
(`recovery.issued`, `recovery.ended`) in `public.operator_events`, with the
operator's name, the host login and the proof's id, never the proof: the act is
on record after the proof's row is deleted 30 days after its end. Ending every
session writes `sessions.ended` ([ADR 0044](0044-audit-log.md)).

## Amended 2026-12-15 (A second factor's codes)

An account with a second factor ([ADR 0056](0056-mfa.md)) logs in in two steps,
and its codes are guessed where its password was. Two counts are added; the
per-address and per-email counts of `/login` are unchanged.

| Counting codes | Gives | Costs |
| --- | --- | --- |
| **Per account, an hour, by every route that checks one (`/login/mfa`, `/reauth`, `/me/mfa/confirm`), fail-closed: `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR`, 10** | a code of a million values gets at most 240 guesses a day, however many addresses send them | someone holding the password can keep the owner from proving a factor for the hour (ADR 0056, D5) |
| Per account, a minute, as passwords | the same shape as the per-email count | 14,400 guesses a day, three codes valid at a time: about a 4 % chance a day |
| Per challenge only | a new login resets nothing an attacker cannot reset | each `/login` with the password gives new guesses |

- `/login/mfa` and `/me/mfa/confirm` are also counted per address
  (`MfaCodeThrottle`, the `auth` limit, apart from `/login`'s), and both answer 503
  when Redis cannot count: no code is ever checked uncounted.
- A code is counted before it is checked and a right one gives its count back, as
  a password is; a step that has nothing to check (a dead challenge, no factor
  waiting) is not counted.
- `/login` itself answers 503 without Redis (since the amendment of 2026-12-26), and so
  it does when the challenge of an account with a factor cannot be stored.

When to revisit: as ADR 0056, and when `mfa_code_failed` events from many
addresses on one account show the hourly count being used to keep its owner out.

## Amended 2026-12-26: without Redis ([ADR 0067](0067-without-redis.md))

- A limit on guessing (`/login`, `/signup`, `/reauth`, codes, password resets) and a resent
  invite refuse with 503 and `Retry-After: 5`: a count per process would allow the limit once in
  each, and again after each restart.
- The general limit, an API key's and its organization's, and the count of wrong keys go on in
  each process, with the same numbers (`core.ratelimit.or_in_process`, and `peek_or_in_process` where
  this record says `peek`). Two processes allow up to
  twice the limit between them.

**When to revisit.** As ADR 0067.
