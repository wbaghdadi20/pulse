# 50. Mail that carries a token: password reset by email

- Status: accepted and built, 2026-12-14, for password reset. The choices settled before it
  (a reset by email, an answer that never says whether the account exists, a link
  that works once for 30 minutes, every session ended after it, a notice mail, the
  counts per address and per email, 503 when they cannot be counted, 404 while mail
  is off) were accepted by the owner with the phase 2 plan on 2026-12-10; the
  engineering choices below are this ADR's. Amended 2026-12-14 for invites by
  email (below), whose API change ships on the 0.3 line: the owner's decision,
  2026-12-14. Amended 2026-12-28: a copy of a mail's queue message mails nothing
  (below).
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

### The choices settled before this record

Their reasons were written down here on 2026-12-28.

- **The same answer whether or not the account exists:** nobody can find out from it which
  addresses have an account.
- **Every session ends with a reset:** whoever knew the old password is logged out.
- **A random token of 32 bytes, stored as its sha256:** a stolen database row cannot be
  used.
- **30 minutes, once:** taken as the usual bounds, with no source named. Why three
  requests an hour per email, and why the routes answer 404 rather than another status
  while mail is off, isn't recorded.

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

`/login`, `/signup` and `/reauth` do the same since
[ADR 0067](0067-without-redis.md).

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
  and queues `accounts.tasks.send_password_reset(<id or None>, <the time>)` from public.
- The task, in public: under the person's row lock (`FOR NO KEY UPDATE`, the login's
  lock), an account that still exists and has a usable password, with no link made or
  used since that time (_Amended 2026-12-28_), gets a new token whose sha256 replaces its row in `password_resets` (`expires_at` 30 minutes on); after
  the commit, `core.mail.send` mails
  `<PULSE_PUBLIC_URL>/password-reset#token=<token>` to the account's stored address
  (`password_reset`, no organization). An unknown address or an account nobody can
  log in to gets nothing; its log line names no one. Retried as above; a permanent
  refusal or a spent schedule ends the link.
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
- The ticket queues mail on a `deliveries` queue: that queue (ADR 0054) takes
  deliveries only, so this mail stays on the default queue.
- The ticket's v3 test "a reset of an MFA account, then a login without a code:
  refused" needs MFA, which does not exist yet: it belongs to ticket 57a, and nothing
  here clears a second factor.

  > Since 2026-12-15 a second factor exists ([ADR 0056](0056-mfa.md)).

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
- Account deactivation exists: since 2026-12-26 a deactivated account gets no link, and
  its pending one is deleted (ADR 0014).
- Reset links regularly arrive after 3.5 minutes (`password reset not mailed`
  WARNING lines): lengthen the schedule or queue resets ahead of checks.
- Reset mail must not wait behind checks: a queue of its own for account mail
  (`deliveries` takes deliveries only, ADR 0054).
- Redis outages make 503s on these routes common ([ADR 0067](0067-without-redis.md) says why
  they are not counted in the process).

## Amended 2026-12-14: invites by email

When Pulse sends mail, an invite's token goes by mail to the invited address, and
nobody else ever holds it: not the inviter, not the operator for an owner
invitation. With mail off, ADR 0040's hand-over is unchanged. The token is made by
the mail task, as a reset link's is (D1).

### Options

How an invite waits for its mail:

| Option | Gives | Costs |
|---|---|---|
| **`token_hash` NULL until the task makes the token; `mail_round` numbers the invite's mails, and the task carries `(invite id, round)`** | no token exists before its mail; a resend makes the earlier token dead at once; a task of an older round finds the round moved and does nothing, so it never overwrites a resent token or its status | a nullable hash (`claim` never matches NULL) and one more column |
| A hash of a random value nobody knows | the column stays NOT NULL | the same effect, said implicitly |
| The Celery task id on the row instead of a round | no new number | ids are not ordered; a retry and a resend are harder to tell apart |

What the inviter sees (`mail_status`, `ck_invite_mail_status`):

| Value | Meaning |
|---|---|
| `queued` | the mail of the current round waits or is being retried |
| `sent` | the relay took it (ADR 0045's meaning, not "read") |
| `refused` | the relay refused the address for good; the hash is cleared |
| `not_sent` | no mail goes for this round: made with mail off, mail turned off before the task ran, or the retries ran out (the hash is cleared) |

The create answer's `token` with mail on:

| Option | Gives | Costs |
|---|---|---|
| **Null (the field is always sent, as every answer field is)** | the inviter never holds a token meant for someone else; clients see one shape whatever the mail setting | a breaking change for a client that reads `token` (below) |
| Left out of the answer | the same | the same break (`response-property-became-optional`), and an answer whose fields depend on a setting |
| Still answered | no break | the inviter holds the token, the risk the mail removes; the task could not make it (D1) |

Resending:

| Option | Gives | Costs |
|---|---|---|
| **`POST /t/<slug>/invites/<id>/resend/`: a new round and 7 new days, at most 3 an invite in a clock hour** | a lost, refused or expired-in-transit mail is one call; the new mail's promise of 7 days holds | an admin can mail an address a few more times (Known limits) |
| Revoke and invite again | nothing to build | a new id, a new audit trail; the list loses who was invited when |

### Decision

- `POST /t/<slug>/invites/` with mail on inserts the invite with no hash, round 1
  and `queued`, and queues `orgs.tasks.send_invite_mail(invite id, 1)` from inside
  the organization after the commit (`invites.queue_mail`). The answer's `token`
  is null and `mail_status` is `queued`. With mail off: the token, once, and
  `not_sent`, as before.
- The task, in the organization's schema: locks the organization's row, then the
  invite; stops when the invite is no longer pending, of another organization than
  the schema's, or of another round; marks `not_sent` when mail is off now;
  otherwise stores the new token's sha256, moves the round on (_Amended 2026-12-28_)
  and commits, then mails
  `<PULSE_PUBLIC_URL>/invites/accept#token=<token>` to the invite's address
  (`invite`, the organization's hourly allowance). Its outcome is written with
  `WHERE mail_round = <the round it moved to>`: a newer round is left as it is. Retried 30 s to
  15 minutes (about 30 minutes in all); a permanent refusal (`refused`) or a spent
  schedule (`not_sent`, an ERROR line `invite mail not sent`) clears the hash, so no
  unmailed token works. Log lines carry the invite id and round, never the token or
  the address.
- The mail says who invited (or "An owner or admin" once that account is gone;
  "Whoever runs Pulse" for an owner invitation), the organization, the role, the
  link, its expiry, and the two API calls (`POST /signup` with `invite_token`,
  `POST /invites/accept` with `token`).
- `POST /t/<slug>/invites/<id>/resend/`, no body: whoever may make an invite of
  its role (an admin invite: the owner, with a recent password). 404 as `DELETE`,
  then the role's 403, 409 while mail is off (nothing to resend: revoke and invite
  again), then the count `invite-resend:<id>` (`invite_resends_per_hour`, 3, in
  `orgs.limits`; inside `fail_closed`: 503 when Redis cannot count; 429 with
  `limit` beyond). The checks run before the count, so a refused caller spends
  none, and again under the organization's lock: a new round, `queued`,
  `expires_at` 7 days from now, an audit entry `invite.resent` (`expires_at`
  before and after), 200 with the invite.
- The operator's `create_organization` and `resend_owner_invite` go through the
  same path: mailed when mail is on (the command says "sent by mail" and prints no
  token), printed once when off.
- `mail_status` shows wherever invites are listed, to the owner and admins only.
- A login that re-hashes an older password hash while another login of the same
  password re-hashed it first keeps the stored hash when the password matches it,
  so it is not answered 401 (`User.check_password`); a password changed meanwhile
  still is (C5).

### The API change

oasdiff 1.41.0, against v0.2.0's schema, reports one error:
`response-property-became-nullable`, `token` of `POST /t/{slug}/invites/` 201.
ADR 0041 calls that breaking. A client that reads `token` from the create answer
gets null once the operator turns mail on; with mail off nothing changes. API keys
can never make invites (`KEY_NEVER`), so only a person's own script could depend
on it.

| Option | Gives | Costs |
|---|---|---|
| **Accept the break on the 0.3 line** | the inviter never holds a token from the first release that mails invites | the 0.3 line opened here and a "Breaking" line in v0.3.0's notes |
| Keep answering `token` with mail on for one deprecated release, then null | the deprecation policy as written: 90 days and a release of notice | for that release the request makes the token, not the task, and the inviter holds it: the risk the mail removes |

The owner's decision, 2026-12-14: accept the break on the 0.3 line. No client of
v0.2.0 depends on it, and keeping the token for a release keeps the very risk the
mail removes. This change opens the line: `SPECTACULAR_SETTINGS["VERSION"]` is
0.3.0 and `orgs/releases.py` names 0.2.0 as `PREVIOUS_RELEASE`, so CI's `compat`
job lets this one oasdiff error through (a new minor below 1.0, ADR 0041 B6) and
still compares the migrations and images with v0.2.0. The field is not marked
`deprecated`: it stays, and with mail off it still carries the token.

v0.3.0's release notes carry it under "Before upgrading", "Application and API":
"The API is not backward-compatible with v0.2.0 for one field. With mail on
(`PULSE_EMAIL_HOST` set), `POST /t/<slug>/invites/` answers `token: null`: the
invitee gets the token by mail, and a script that read `token` reads `mail_status`
instead and lets the invitee use the mailed link. With mail off nothing changes."
Its "Deprecated" section: "None: the field is not deprecated; it is null with mail
on."

### Known limits

- No web page behind the invite link either: opening it in a browser shows an API
  error. The mail names the API calls.
- `sent` means the relay took the mail; bounces are not seen.
- A mail lost to a worker killed mid-send or a broker outage at commit leaves the
  invite `queued` until someone resends it.
- An admin can make Pulse mail any address: at most the organization's
  `emails_per_hour` (100) in all, resends included; the resend count only bounds
  how often one invite is mailed (3 an hour).
- The resend count is a fixed clock hour: up to 6 across an hour's edge.
- Invite mails wait behind checks on the default queue: `deliveries` takes
  deliveries only (ADR 0054), and a queue of its own for account mail is not
  scheduled.
- The mail shows the organization's name as it was set: by the operator, or while
  sign-up is open by whoever signed up. It is written on one line (line breaks
  become spaces), so a name cannot add a line such as a second "Accept:".

### When to revisit

- A web interface exists: the invite link opens a page that signs up or accepts.
- Bounce handling exists: `refused` from a bounce, not only from the relay's answer.
- Invites sit `queued` for long (a sweep that requeues them, like ticket 34's for
  alerts).
- Invite mails wait behind checks for long: a queue of its own for account mail.

## Amended 2026-12-28: a copy of a message mails nothing

A mail's queue message can run more than once. The broker hands a message out again
once a worker has held it for an hour (its visibility timeout,
[ADR 0021](0021-early-ack-and-grace-period.md)): one that waits for a process while all
are busy, or a retry waiting for a place under the organization's hourly mail limit. Each
copy made a new token, so one invite, or one request for a reset, sent several mails of
which only the last had a working link.

Run with a real worker, Postgres, Redis and an SMTP server, the hour scaled to 10 s and
the broker's look for such messages to every 10 s:

| Run, an invite and a reset each | Before: mails, working links | Now |
|---|---|---|
| The only process busy for 25 s | 3, 1 | 1, 1 |
| 3 processes busy for 25 s, the relay takes 2 s: the copies run at the same moment | 3, 1 | 1, 1 |
| The only process busy for 25 s, the worker killed after the relay took the mail | 3, 1 | 1, 1 |
| The relay refuses the first try for now, the retry waits 30 s | 4 (invite), 3 (reset), 1 | 1, 1 |

| Option | Gives | Costs |
|---|---|---|
| An invite already `sent` mails nothing | one line | copies at the same moment, and those after a crash before `sent` is written, still make the first link dead; a reset has no such state |
| A lock or a lease while the mail is with the relay | one mail at a time | a copy after the lease still replaces the link of a mail whose outcome was not written; a length to choose, a column or Redis |
| The same token in every attempt, computed from a key or stored encrypted | every mail's link works, a retry's too | the token can be made again from what Pulse keeps, where only its sha256 is kept today; copies still mail; a used reset link could come back with a copy |
| Every link made stays live until one is used, a person sends again, or it expires | no mail that went has a dead link, a retry's or a copy's included, and a copy makes up for a killed worker | a table of hashes in place of one column; copies still mail; several live links for one invite or account, against "only the newest link works" |
| **An attempt takes the message's turn in the commit that stores its token (chosen)** | one token and at most one mail for each message, whenever its copies run; no new column, setting or lock | a copy no longer makes up for a worker killed before the relay had the mail (Known limits) |

- **Invites:** an attempt moves `mail_round` on, and its retry carries the new round.
  A copy finds its round gone, as a task from before a resend does.
- **Resets:** nothing on the account numbers its requests, and a used link's row is gone.
  The message carries when the link was asked for, on the database's clock, and a retry
  when the failed attempt made its link. Under the person's lock, an attempt does nothing
  when a link was made, or a password reset (its account event), after that time. So a
  copy cannot mail a new link after a reset either, and a late retry no longer replaces
  the link of a newer request (D6). When the last attempt fails, its link expires at once
  and its row stays, so a copy does not start the schedule again. The clean-up deletes
  rows a day after their link's end; a message whose time is over a day old does nothing,
  so a copy mails nothing then either.
- **A reset's message without a time**, queued by a release before this one, is mailed, as
  that release did (ADR 0041, point 6), and its retry carries one. Only for copies of
  such a message does the promise not hold.
- **The notices** of a changed password or second factor carry no secret: a copy mails
  the same text again.

Known limits:

- A worker killed after it stored the token and before the relay had the mail: no mail
  goes, whatever copies follow. An invite stays `queued` until it is resent, a person asks
  for a reset again. Pulse cannot tell this from a mail that went, whose link works.
- Reset requests of one account that wait together, a pending retry included, share one
  mail: that of the first message to run after they were all made. If its worker is
  killed as above, none of them gets a mail, and the person asks again.
- A reset message that waited over a day in the queue mails nothing: the person has asked
  again or given up.
- A retry still makes a new token (D1): when the relay took a mail and its answer was
  lost, the first mail's link is dead and the second's works.

When to revisit: invites stay `queued` after workers were killed (a sweep that queues them
again), or people report a dead link in the first of two mails (the last limit above; the
same token in every attempt, or every link live until one is used).
