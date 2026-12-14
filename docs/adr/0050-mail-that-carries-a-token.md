# 50. Mail that carries a token: password reset by email

- Status: accepted and built, 2026-12-14, for password reset. The ticket's choices
  (a reset by email, an answer that never says whether the account exists, a link
  that works once for 30 minutes, every session ended after it, a notice mail, the
  counts per address and per email, 503 when they cannot be counted, 404 while mail
  is off) were accepted by the owner with the phase 2 plan on 2026-12-10; the
  engineering choices below are this ADR's. Invites by email will amend it with
  their own flow.
- Builds on: [ADR 0016](0016-rate-limiting.md) (rate limiting),
  [ADR 0026](0026-schema-per-tenant.md) (public tables, tasks that carry their
  schema), [ADR 0029](0029-backups.md) (tables a restore leaves out),
  [ADR 0030](0030-sessions.md) (sessions checked on every request),
  [ADR 0032](0032-settings-checks-at-start.md) (settings checked at start),
  [ADR 0045](0045-outgoing-email.md) (outgoing mail).

## Context

A person who forgets their password has no way back but asking the operator, who
can only lift the wrong-password count with a recovery proof (ADR 0016); nobody can
set a password for them. Mail now leaves Pulse (ADR 0045), so a link sent to the
account's own address can prove the person holds it. A link that sets a password is
a credential: whoever reads it owns the account for its lifetime. So the questions
are where the token exists, how long it works, what a request may tell a stranger,
and what a reset ends.

## Options

### Where the token is made (D1)

| Option | Gives | Costs |
|---|---|---|
| The request makes it and queues it to the task | the request knows it | the token sits in Redis (the broker's queue is on disk) for the retries' minutes, and in anything that records task arguments; Redis holds ids, not secrets (SECURITY.md) |
| **The task makes it, stores its sha256 and sends it in the same attempt** | no secret leaves Postgres and the relay; each attempt makes a fresh token, so after a retry only the newest mailed link works | a retry after a mail that did arrive but was reported as failed leaves that earlier link dead (at least once, never two live links) |
| The request encrypts it into the message | the request knows it | a key to keep and rotate, for nothing the task-made token lacks |

### How the live link is stored (D14)

| Option | Gives | Costs |
|---|---|---|
| **One row per account in `password_resets` (`uq_password_reset_user`), deleted when used** | one live link per account by a constraint; single use is the row being gone; nothing to sweep but unused rows | no history of links (the account events hold the resets) |
| The recovery proof's shape: used and ended columns, a partial unique index | history in the table | more states for the same rule |

### What the request does (D13)

| Option | Gives | Costs |
|---|---|---|
| **Count, look the account's id up, queue it (`None` for an email with no account), answer 202** | no address in the broker's message, nor in the line a worker logs on receiving it (Celery prints a task's arguments at INFO); a known and an unknown address make the same indexed read and queue one message each, so they take the same time and get the same bytes | one indexed read per request; a message that does nothing for an email with no account |
| Count, queue the email, answer 202; the task looks the account up (the first version, changed after its security review) | the request reads no table | the address waits in Redis, and every worker writes it to its log when it receives the message, for addresses with no account too |
| Look the account up, queue only for an account | no message for an unknown address | a known address costs one queueing more: its time differs |

### How the requests are counted (D11)

| Option | Gives | Costs |
|---|---|---|
| **Fixed windows in Redis: per address (the login limit's number, its own scope), per email (3 an hour, keyed by an HMAC of the email)** | unknown addresses are counted like known ones; one client's flood does not spend the person's own requests (the email is not counted past the address's limit); no table for counts | up to twice a limit across a window's edge (ADR 0016) |
| Counting in Postgres | durable counts | unknown addresses have no row; a table for counts |

Over either count the answer is still 202 and nothing is queued: a different answer
would say the email had been asked about.

### Redis down (D12)

| Option | Gives | Costs |
|---|---|---|
| **503 with `Retry-After: 5` (`core.ratelimit.fail_closed`)** | the limits hold whenever the route answers; a client knows to retry | resets wait for Redis |
| Let requests through uncounted | resets keep working | a flood is unbounded exactly when Redis is in trouble |
| Today's 500 | nothing to build | reads as a bug |

`/login`, `/signup` and `/reauth` keep their 500 for now; moving them onto the same
helper is ticket 42's.

### How long a reset mail is retried (D6)

| Option | Gives | Costs |
|---|---|---|
| The 30 minutes of the ticket's invite window | the same schedule everywhere | a link arriving half an hour later replaces the token of a newer request the person made meanwhile |
| **30, 60 and 120 s (about 3.5 minutes) for the link; 30 s to 15 minutes (about 30) for the notice** | the person is waiting for the link and asking again is one call; the notice has no one waiting | a relay out for more than 3.5 minutes means asking again |

Attempts are counted, not clock time: no comparison of times written by two
processes. A mail limit that asks for a longer wait (`MailRateLimited.retry_after`)
is honoured and counts as an attempt. Each delay has up to a tenth of jitter.

### A login racing a reset (C5)

`login` checks the password, then opens the session under the person's row lock. A
reset committing between the two ends every session but cannot end one that does
not exist yet; the login would then open a session with the old password.

| Option | Gives | Costs |
|---|---|---|
| **Under the person's lock, the login checks the stored hash is still the one it verified, else 401** | no session made with the old password survives a reset | one indexed read per login |
| Check the password under the lock | the same | the argon2 hash inside the lock: every login of the person waits ~30 ms longer |
| Accept it | nothing to build | "every session ends" is not true |

A login whose stored hash was made with older settings writes a new hash of the
password it checked. A reset committing between that check and that write would be
undone: the old password back, and C5's check passing on the hash just written.
That write is made only over the hash it checked (`User.check_password`), so a reset
in between wins and the login answers 401
(`test_a_login_upgrading_the_old_hash_racing_a_reset_leaves_the_new_password`).

## Decision

- `POST /password-reset {"email"}` answers 202 `{"detail": "If an account exists, a
  mail was sent."}` for every address; it counts the client's address
  (`PULSE_AUTH_RATE_LIMIT_PER_MINUTE` a minute, scope `reset-address`) and then the
  email (3 an hour), both inside `fail_closed`, reads the account's id by its email
  and queues `accounts.tasks.send_password_reset(<id or None>)` from public.
- The task, in public: under the person's row lock (`FOR NO KEY UPDATE`, the login's
  lock), an account that still exists and has a usable password gets a new token whose
  sha256 replaces its row in `password_resets` (`expires_at` 30 minutes on); after
  the commit, `core.mail.send` mails
  `<PULSE_PUBLIC_URL>/password-reset#token=<token>` to the account's stored address
  (`password_reset`, no organization). An unknown address or an account nobody can
  log in to gets nothing; its log line names no one. Retried as above; a permanent
  refusal or a spent schedule deletes the row.
- `POST /password-reset/confirm {"token", "password"}`, throttled per address
  (`PasswordResetThrottle`, scope `reset`, fail closed): a token with no live row
  is 400 on `token`; the password follows sign-up's rules with the account's email;
  then one transaction locks the person's row, spends the link with
  `DELETE ... RETURNING`, sets the password, revokes every open session (access
  tokens stop at their next request: ADR 0030) and writes the `password_reset`
  account event; after the commit, `send_password_notice(user_id)` mails the
  notice (`account_notice`).
- While mail is off both routes answer 404 to `POST`; the operator's recovery
  proof stays the only way back.
- The link's origin is `PULSE_PUBLIC_URL`, required with mail on and `https://`
  outside development (`pulse.E031`); the token is in the fragment, which browsers
  never send to a server, so no access log on the way holds it.
- The link's lifetime and the per-email count are settings with the ticket's
  numbers as defaults: `PULSE_PASSWORD_RESET_LINK_MINUTES` (30, 5 to 120: time
  to get the mail and open it, at most two hours) and
  `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` (3, 1 to 20), both bounded at start
  (`pulse.E032`). The operator sets them; the retry schedules stay constants, being
  how Pulse copes with a relay rather than a policy.
- A link's expiry is written and compared on the database's clock
  (`core.db.database_clock()`): the worker writes it, the api reads it, and two
  hosts' clocks may differ.
- `password_resets` rows expired over a day are deleted daily at 03:25 UTC. A
  restore of one organization leaves the table out, so no link from before a dump
  works again; a whole-database restore brings back the dump's links and passwords
  (Known limits).
- Account events and logs carry user ids, never the token, its hash or the address.

### Where the ticket met the code

- The ticket's account event `password.reset` is the audit log's style; account
  events are snake case (`password_reset`).
- The ticket's `https://<PULSE_PUBLIC_URL>` would double the scheme: the setting
  holds it.
- The ticket queues mail on a `deliveries` queue, which does not exist (ADR 0045
  left it to email destinations, ticket 33): the default queue.
- The ticket's v3 test "a reset of an MFA account, then a login without a code:
  refused" needs MFA, which does not exist yet: it belongs to ticket 57a, and nothing
  here clears a second factor.

## Consequences

- A forgotten password no longer needs the operator while mail is on.
- One more public table, one more daily task, two public routes, one indexed read
  per login.
- `DJANGO_SECRET_KEY` keys one more HMAC (the per-email count's key): rotating it
  restarts these counts too.
- A reset mail waits behind checks on the default queue.

## Known limits

- There is no web page behind the link: opening it in a browser shows an API
  error. The mail names the API call.
- A reset does not revoke API keys the person made (they belong to the
  organization) nor a live recovery proof (it works only with the new password).
- Two reset mails sent within the same second may arrive in an order that leaves the
  earlier link the live one.
- The link is retried about 3.5 minutes; a longer relay outage means asking again.
- A whole-database restore (docs/RESTORE.md, A) brings back every password as the
  dump had it, the ones a reset replaced since included, often a stolen one: A7
  tells the operator to have those people reset again.
- Anyone can spend an email's requests: each mails the account a link (unwanted
  mail, at most `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` an hour, 3 by default), and
  the person's own request later that hour mails nothing. Their newest link still
  arrives; the wait is at most the rest of the hour.
- Reset mail shares the installation's mail minute (`PULSE_EMAIL_MAX_PER_MINUTE`)
  with alerts. Only accounts get mail, each at most 3 an hour by default, so
  requests for 20 accounts from 12 client addresses fill one minute of the default
  60; alerts then wait for the next minute's slots (ADR 0045).
- The per-email count is a fixed clock hour: up to twice the count (6 by default) across an hour's edge.
- Without mail, a reset needs the operator's recovery proof.
- The retention of expired links (a day) is a constant until retention settings
  exist (ticket 61).

## When to revisit

- A web interface exists: the link opens a page that posts to
  `/password-reset/confirm`.
- MFA exists (57a): a reset must not clear a second factor, and its test moves here.
- Account deactivation exists (ticket 46): a deactivated account gets no link.
- Reset links regularly arrive after 3.5 minutes (`password reset not mailed`
  WARNING lines): lengthen the schedule or queue resets ahead of checks.
- Mail must wait on its own queue (ticket 33's `deliveries`).
- Redis outages make 503s on these routes common: an in-process fallback count
  (ticket 42).
