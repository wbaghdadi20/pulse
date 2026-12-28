# 45. Outgoing email: one SMTP relay, exact limits, every outcome recorded

- Status: accepted and built, 2026-12-11. The choices settled before it (SMTP to one
  relay, Mailpit, the in-memory backend in tests, plain text, headers made safe in
  one place, TLS outside development, the outcome table, the limits, no mail in a
  request) were accepted by the owner with the phase 2 plan on 2026-12-10; the
  engineering choices below are this ADR's.
- Builds on: [ADR 0002](0002-layering.md) (layers), [ADR 0003](0003-database-enforced-rules.md)
  (rules the database holds), [ADR 0026](0026-schema-per-tenant.md) (public and
  tenant tables), [ADR 0029](0029-backups.md) (tables a restore leaves out),
  [ADR 0032](0032-settings-checks-at-start.md) (settings checked at start),
  [ADR 0039](0039-limits-as-data-and-api-keys.md) (limits read through
  `limits_of`), [ADR 0041](0041-releases-that-stay-compatible.md) (compatible
  migrations), [ADR 0043](0043-supply-chain-checks.md) (images pinned by digest).

## Context

Pulse sent no mail. Email destinations for alerts, invites sent by email, password
reset and notices about a person's account all need one safe way to send it. Mail
leaves Pulse's network, carries what people typed (a monitor's name in a subject,
an invitee's address), costs the relay's quota, and lands in spam when the sending
domain is not set up. The ticket fixes the product side: one relay of the
operator's choice, TLS outside development, limits for the installation and for
each organization, a record of every message without its address or content, and
never in a request.

## Options

### How mail leaves Pulse (ticket)

| Option | Gives | Costs |
|---|---|---|
| **SMTP to one relay the operator configures** | every provider speaks it; Django sends it with no new package; changing provider is changing settings | Pulse never hears of bounces or complaints after the relay accepted a message |
| A provider's HTTP API (django-anymail) | bounce and complaint webhooks, analytics | a dependency, and a tie to one provider |
| Straight to the recipients' servers | no relay to pay for | most of it lands in spam |

### What catches mail in development (ticket)

| Option | Gives | Costs |
|---|---|---|
| **Mailpit** | a maintained catcher with a page and an HTTP API, no code of ours | a third-party image in compose, pinned by digest like the others |
| An SMTP listener in `catcher` | no new image | code to write and keep |
| MailHog | the same as Mailpit | no longer maintained |

### The other choices settled before this record

Their reasons were written down here on 2026-12-28. What the table costs and what the two
refused options give had not been recorded: added that day.

| Where a message's outcome is recorded | Gives | Costs |
|---|---|---|
| **A table, `outgoing_mail`** | failures are counted from Postgres like every other figure; the limits are exact without Redis | a table to keep and to empty |
| Log lines only | no table | seen only where the logs are collected |
| Counters in Redis | fast | lost with Redis, approximate |

- **Plain text, one connection a message:** mails are few, each is bounded by its
  caller's timeout, and there is no pool to manage.
- **Headers made safe in one place:** every later sender (invites, resets) gets the same
  protection.
- **TLS outside development:** the relay's login and every message would otherwise cross
  the network in clear.
- **The in-memory backend in tests:** no network, and `mail.outbox` shows every message.
- **60 a minute for the installation, 100 an hour for an organization:** the first is meant
  to be set to the relay's own limit. How the two defaults were chosen isn't recorded.

### Django's settings (D1)

| Option | Gives | Costs |
|---|---|---|
| **`MAILERS["default"]`** | the API Django 6.1 supports; no deprecation warning; tests still get the in-memory backend for every alias | the ticket said `EMAIL_*` |
| `EMAIL_*`, as the ticket wrote | the familiar names | deprecated in 6.1 (`RemovedInDjango2028Warning`): a forced rewrite at the next major |

### Which backend (D2)

| Option | Gives | Costs |
|---|---|---|
| **`core.mail.SMTPBackend`, Django's SMTP backend with its own `send_messages`** | the relay's answer to the message (code and text) for the record, the log and the test command; Django's TLS, login and timeout unchanged; tests still swap it for the in-memory one | a subclass that follows Django's backend across majors |
| Django's backend as it is | nothing of ours | `send_messages` returns a count and drops the answer: no reply code to record or print |
| smtplib in `core.mail`, no Django backend | full control | tests could not read `mail.outbox` |

### Exact limits (D5)

| Option | Gives | Costs |
|---|---|---|
| **An advisory transaction lock (`MAIL_LOCK`, 7_011_987) around count and reservation, then the relay outside any transaction, then the row's result** | exact with any number of workers; no lock held during the network conversation; a crash between the two leaves a `sending` row that still counts, so it never under-counts | every reservation is serialized; a row can stay `sending` |
| Count and record after sending, the lock held across the conversation | one transaction | every message of the installation waits for the slowest relay conversation; a transaction open for seconds |
| No lock | nothing serialized | over the limit by up to the number of processes sending at once |
| Counters in Redis | fast | lost with Redis; approximate (ticket) |

A worker frozen, or cut off from Postgres, while it holds the lock loses it after 5 s
(`LOCK_IDLE_MS`, added 2026-12-28). Until then nothing took it back: Postgres ends no idle
transaction by default, and a lost connection only after TCP's 2 h 11 min, and all that
time no mail of the installation left. Run with a holder stopped by a signal: still held
after 60 s, now free after 5.0 s.

| Option | Gives | Costs |
|---|---|---|
| Nothing, `/ready/pipeline` reports it | no change | someone must find and end the session; alerts by mail wait until then |
| A bound for every connection, in the database's settings | covers every lock | a pause in any other transaction would then fail it: each needs its own look |
| **`idle_in_transaction_session_timeout` in the reservation's transaction (chosen)** | the others go on after 5 s | a worker that pauses for 5 s right there and wakes finds its session ended: `MailLimitsBusy`, retried, no mail lost or sent twice, since the relay was not asked yet |

A worker cut off for longer than that is not told why: its connection is simply gone, as
when Postgres restarts. So every `OperationalError` of the reservation is `MailLimitsBusy`,
not only the lock's: whatever the database could not finish, the relay was not asked.
When only the answer to the `COMMIT` was lost, the reservation did happen: its row stays
`sending` and takes a place in the limits for its minute and its hour, so fewer messages
leave, never more.

Why 5 s: a reservation holds the lock 2 to 3 ms (1,600 of them by 1 and by 8 senders at
once, the longest 10 ms, on a laptop), and a delivery that found it busy for 2 s tries
again 7.5 s later at the soonest, when it is free.

### Reading an organization's limit from `core` (D4)

| Option | Gives | Costs |
|---|---|---|
| **`core.mail` imports `orgs.limits` and reads `limits_of(organization).emails_per_hour`** | the one place limits are read stays the one place (ADR 0039); callers cannot pass a wrong limit | `core` depends on `orgs` (limits, models, tenancy), as `core/system_checks.py` already depends on `monitors.models`. No cycle today: `orgs.limits` imports only `core.errors`. An `orgs` module that sends mail (invites by email) imports `core.mail` inside its function, or the limit moves |
| Each caller passes its limit | `core` imports no app | the rule is repeated in every caller (tickets 33, 56, 57, 57a) |
| A new top-level `mail` app | no `core` to `orgs` dependency | a new package (Dockerfile, mypy, first-party list) where the ticket names `core.mail` |

### Never in a request, never in the caller's transaction (D6)

| Option | Gives | Costs |
|---|---|---|
| **A `ContextVar` set by `RequestIDMiddleware` and cleared with the request id; the reservation's `atomic(durable=True)`** | explicit; a request that tries raises at once; a caller holding a transaction fails fast instead of holding its locks during SMTP | the durability check is skipped inside Django's test transactions, so its test runs without one |
| A `request_started` receiver in `core.mail` | no change to the middleware | a rule hidden in a signal |
| Looking at the call stack | nothing to set | fragile |

### Whose allowance a message spends (D7)

Inside an organization's schema, `send` takes only that organization: a task of
acme cannot spend globex's hourly allowance, nor send uncounted mail with none.
From `public` (invites, password reset, the test command) any organization or none
is allowed.

### The timeout (D8)

smtplib's timeout bounds each read from the socket, not a step or the
conversation. A reply may run over any number of continuation lines (`250-`,
`220-`), and smtplib reads them without a limit, so a relay that sends one line
just inside the timeout, again and again, holds a message as long as it likes
(smtplib's `getreply`). Before STARTTLS, anyone on the path can do the same. Options rejected: a deadline
reset before each command (smtplib's internals), a thread joined with a timeout
(leaves it running). The calling task's hard time limit is the only bound on a
whole attempt: a task that sends sizes it as that deadline.

### Headers (D9, D10)

Every character of Unicode category Cc, Zl or Zp (CR, LF, TAB, NUL, U+0085,
U+2028, U+2029) in the subject or a header value becomes a space. A header name is
`[A-Za-z0-9-]{1,64}` and none Pulse sets itself (From, To, Cc, Bcc, Sender,
Reply-To, Return-Path, Message-ID, Date, Subject, MIME-Version, Content-*). `to` is
one plain address (`validate_email`, no display name). The sender is
`PULSE_EMAIL_FROM` only. The Message-ID is on the sender's domain, not the
container's host name, and goes into the log line.

### The certificate test (D13)

| Option | Gives | Costs |
|---|---|---|
| **The production backend's `ssl_context` checked (host name, `CERT_REQUIRED`), and a STARTTLS that raises `SSLCertVerificationError` ending as `MailUnavailable` with an ERROR line** | no new package | the real handshake is the README's step with a real relay |
| `trustme` in the dev dependencies | a real wrong-name handshake in the suite | a package to pin, audit and bump for one test |
| A committed key pair | the same | the private-key hook and gitleaks refuse it |

## Decision

- Settings `PULSE_EMAIL_HOST` (blank: mail off), `PULSE_EMAIL_PORT` (587),
  `PULSE_EMAIL_USER`, `PULSE_EMAIL_PASSWORD`, `PULSE_EMAIL_SECURITY` (`starttls`,
  `tls` or `none`), `PULSE_EMAIL_FROM` and `PULSE_EMAIL_MAX_PER_MINUTE` (60, 1 to
  10,000) make `MAILERS["default"]` with `core.mail.SMTPBackend`. Start checks
  `pulse.E017` (port), `E018` (security), `E019` (sender, with a host), `E020`
  (`none` with a password), `E021` (`none` with `DJANGO_DEBUG` false), `E022`
  (limit), `E023` (a login or password that is not ASCII, which smtplib cannot
  send and would put into its error), and the warning `pulse.W001` (`mailpit` with `DJANGO_DEBUG` false).
- `core.mail.send(to, subject, body, *, kind, organization, headers, timeout)`, in
  this order: refuses in a request (`RuntimeError`); `MailOff` with no host; checks
  the recipient and the headers (`ValueError`); checks the organization against
  the schema (`ValueError`); reserves under `MAIL_LOCK`, waiting at most 2 s
  and keeping it at most 5 s without a word to Postgres (`MailLimitsBusy`, a
  `MailUnavailable`, as for a connection lost there; nothing recorded, unless only the
  answer to the `COMMIT` was lost); over a limit it records `rate_limited` and
  raises `MailRateLimited(retry_after)`, the time until the window's oldest counted
  message leaves it, at least a second, the longer of the two when both are full;
  hands the message to the relay; records the result. Messages held back never
  count, so retrying callers cannot keep a limit closed.
- Outcomes: the relay's 2xx after the message is `sent`; a 5xx refusal of the
  recipient is `MailRefused(permanent=True)`; any other refusal is temporary,
  a refused login or sender logged at ERROR (the operator's configuration); a 5xx
  answer to the message itself is temporary on purpose, since the ticket names only
  the recipient's refusal as final; no connection, no answer within the timeout,
  no STARTTLS offered, a certificate that fails verification or no AUTH offered
  for Pulse's login is `MailUnavailable`, the last three at ERROR. Never a
  fallback to clear text.
- `outgoing_mail`, in `public`: `created_at` on the database clock, `kind`
  (`alert`, `invite`, `password_reset`, `account_notice`), the organization
  (`DB_SET_NULL`), the recipient's domain, the result (`sending`, `sent`,
  `refused_permanent`, `refused_temporary`, `unavailable`, `rate_limited`) and the
  relay's code, each kept to its values by a CHECK. Indexes on `(created_at)` and
  `(organization_id, created_at)`. Deleted after 30 days by a daily task at 03:20
  UTC (`OUTGOING_MAIL_KEPT`, a constant until retention settings exist). Left out
  of a restore: it is a log, not data to restore.
- Log lines carry the Message-ID, the recipient's domain, the kind and the relay's
  code; the relay's words at most 200 characters on one line, with the recipient's
  address, the relay login and its password replaced by `[...]`. Never the full
  address, the subject, the body or the password. A `MailRefused` is raised without
  smtplib's error chained, which holds the relay's raw words.
- `manage.py send_test_email --to <address>` (`make send-test-email TO=<address>`)
  calls the transport directly: the operator's test of the relay is neither
  limited nor recorded, and works before migrations.
- Mailpit, at the version and index digest pinned in `compose.yaml`, in the `demo` profile; its
  page on `127.0.0.1:8025`, its SMTP port only on the compose network.

### Where the ticket met the code

- "Set Django's `EMAIL_*`": `MAILERS` instead (D1).
- "The in-memory backend, set in the test settings": Pulse has no test settings
  module; Django's test setup already swaps every `MAILERS` alias for the
  in-memory backend, and a test says so. Tests start with mail off (`mail_off`
  fixture), whatever `.env` says, because pytest runs with `DEBUG` false.
- "`send_test_email` writes nothing" and "every message goes through `send`, which
  records it": the command calls the transport, which `send` wraps.
- "The hourly clean-up": the deletions in `public` are daily; this one runs at
  03:20 beside them.
- "Only from tasks on the `deliveries` queue": this ADR enforces what `core.mail`
  can (no request, no caller transaction). The `deliveries` queue (ADR 0054) takes
  deliveries only, an email destination's mail among them; account mail stays on
  the default queue, and a queue of its own for it is not scheduled.
- "The demo targets read Mailpit's API": no demo step sends mail yet; the first
  one that does reads it.

## Consequences

- One relay for the whole installation; changing provider is changing six
  settings and running `make send-test-email`.
- Each message costs a reservation (a lock, two indexed queries, an insert) and an
  update, besides the relay's conversation.
- The relay is trusted configuration: the SSRF guard does not apply to it, and
  nothing a customer sends can change where mail goes.

## Known limits

- The timeout bounds each read, not the conversation: a relay that trickles reply
  lines holds a sending task until its hard time limit, which then leaves a
  `sending` row (D8).
- At least once: when the task dies after the relay accepted, its caller may send the
  message again. A result the database does not take changes nothing for the caller
  (since 2026-12-28): the row stays `sending`, `mail result not recorded` in the log.
- A crash between the reservation and the result leaves a `sending` row: it counts
  like a sent message inside each window (the installation's minute, the
  organization's hour), and reads as "unknown" until it is deleted, 30 days on.
- One organization can fill the installation's minute: its own limit (100 an
  hour) is above the installation's (60 a minute by default), so a burst from acme
  holds back every organization's mail for up to a minute. ADR 0054 ("Slack and
  email") decides it: one shared minute for now, account mail first when resets
  are seen waiting on alert mail.
- `sent` means the relay accepted the message; bounces and complaints after that
  stay in the relay's dashboards.
- A 5xx answer to the message (not to the recipient) is retried for the caller's
  window.
- The operator's test messages are neither limited nor recorded.
- 30 days is a constant until retention settings exist.
- Reservations are serialized by one lock, each a lock, two indexed queries and an
  insert: 2 to 3 ms (_Exact limits_); not measured on a loaded server (revisit below).

## When to revisit

- Bounces or complaints must reach Pulse (a destination disabled after hard
  bounces): a provider's HTTP API, option (b).
- A second relay, or a sender per organization, is asked for.
- `sending` rows older than an hour turn up more than once a month (DEBUGGING.md,
  _Mail is not arriving_): reconcile them, or record the result in the
  reservation's place.
- A Django major changes the SMTP backend's `open`, `close` or `send_messages`.
- An `orgs` module needs `core.mail` at import time (D4): move the limit lookup
  behind a function `orgs` owns, or pass the limit in.
- One organization's burst holds back another's mail in practice (`rate_limited`
  rows, or `delivery_rate_limited` lines for mailboxes, of several organizations in one
  minute): a share of the minute per
  organization.
- Mail volume nears `PULSE_EMAIL_MAX_PER_MINUTE`'s ceiling of 10,000: the lock is
  then the bottleneck; count in Redis with Postgres as the record.

## Amended 2026-12-14: alert mail ([ADR 0054](0054-delivery-per-destination.md))

- `send` and `transport` take an optional `message_id` (a UUID): the message's
  `Message-ID` is then `<that id@the sender's domain>`, the same on every attempt,
  where every other caller keeps a new one per message. A caller still cannot set
  the header itself. `message_id_of` gives the same value, for `In-Reply-To`.
- Email destinations send from the `deliveries` container, `kind` `alert`, for
  the organization the delivery belongs to.
- How the installation's minute is shared is decided in ADR 0054, "Slack and
  email": one minute for everything, as built.
