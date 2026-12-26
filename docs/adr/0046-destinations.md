# 46. Destinations: generic delivery, channels as strategies, credentials encrypted

- Status: accepted; built in parts. The outbound path (ADR 0015, amended
  2026-12-14), the encryption, the `notifications` app and its table, and the
  endpoints (section "The endpoints") on 2026-12-14. Sending to a destination is
  not built here (section "Not done here"). The
  choices settled before it (three types, every credential encrypted, `scope`, one outbound
  path, a separate allow list, a password for a URL change, soft delete) were
  accepted by the owner with the phase 2 plan on 2026-12-10; the engineering
  choices below are this ADR's.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database holds),
  [ADR 0015](0015-ssrf-guard.md) (the address guard), [ADR 0026](0026-schema-per-tenant.md)
  (tenant tables, no foreign key across schemas), [ADR 0029](0029-backups.md)
  (dumps and restores), [ADR 0032](0032-settings-checks-at-start.md) (settings
  checked at start), [ADR 0041](0041-releases-that-stay-compatible.md) (migrations
  that work with the previous release), [ADR 0044](0044-audit-log.md) (operator log),
  [ADR 0045](0045-outgoing-email.md) (the `email` type sends through it).

## Context

Every alert of every organization goes to one operator URL (`PULSE_WEBHOOK_URL`),
so Acme's incidents reach whoever reads Globex's. Each organization needs its own
receivers: webhooks people write, Slack channels and mailboxes. A Slack incoming
webhook URL is itself a credential, and so is a webhook URL with a token in its
path or query (`https://hooks.example.com/T0/abc123secret`), so a dump of the
database must not reveal them. Those URLs come from customers and Pulse calls them
from inside its own network, with the same SSRF risk as a monitor's URL.

## Options

### Where destinations live

1. **In `monitors`, next to alerts.** One app, but every future sender of
   notifications (reports, system messages) would import monitors.
2. **A tenant app `notifications`, generic** (chosen). It holds destinations and,
   later, deliveries; it may import `core`, `orgs` and `audit`, never `monitors`
   (`tests/notifications/test_imports.py` reads every module's imports). What
   triggers a notification stays apart from how it is delivered, and dependencies
   go one way.

### Channels

1. **A class hierarchy with a base class.** Inheritance for three functions.
2. **`if type == ...` in the services.** Every new channel edits the services.
3. **A `Strategy` protocol and a registry `STRATEGIES[type]`** (chosen): each type
   validates its fields and says what may be shown; delivery adds sending. A
   paging API later is one more strategy. The field is named `type`: in deliveries
   `kind` will name an event (`incident.opened`).

### What is encrypted

1. **Webhook URLs encrypted like Slack's** (chosen, owner's review 2026-12-10): a
   token in a path or a query is protected in dumps and backups. Cost: admins see
   only the scheme, host and port, and every send decrypts.
2. **In clear, with query values masked when shown.** A token in the path stays
   readable in every dump.
3. **Only the query encrypted.** Half a protection, two shapes to handle.

An email address is not a credential: it stays in clear, as personal data shown
only to those who manage destinations.

### The other choices settled before this record

Their reasons were written down here on 2026-12-28.

- **Three types:** a webhook serves a receiver someone writes; Slack and email reach
  people who have none.
- **One outbound path for checks and destinations:** two copies of the address guard
  would drift apart.
- **A list of private hosts of their own:** the monitors' list may hold `api`, Pulse
  itself, which no destination may call.
- **`scope` from the first version:** the table does not change when another kind of owner
  is added, and `notifications` still knows nothing of monitors.
- **A webhook's secret is made by Pulse and shown once:** a secret a person picks is often
  one used elsewhere, and showing it again would put it on more screens and in more logs.
- **Slack only under `PULSE_SLACK_WEBHOOK_BASE`:** a fixed host keeps a Slack destination
  from being a POST to anywhere; any other URL is a webhook. Cost: tools that accept
  Slack's format on another host are refused.
- **An email address without a confirmation code:** while sign-up is closed nobody can make
  an organization only to send mail, those who manage destinations see the address, and
  mail is limited per organization. Cost: an admin can make Pulse mail any address.

### The cipher

1. **Fernet from `cryptography`** (chosen): AES-128-CBC with HMAC-SHA256,
   timestamped tokens, rotation built in (`MultiFernet`), maintained and hard to
   misuse.
2. **AES-GCM by hand.** Smaller tokens; nonce handling would be ours.
3. **Postgres `pgcrypto`.** The key would travel in SQL and land in
   `pg_stat_statements` and the logs.

### How a model declares an encrypted column

1. **A declaration on the model**, `ENCRYPTED`, a tuple of `EncryptedColumns`, each
   naming a ciphertext and its key id column (chosen; one pair until ADR 0068): the column and its declaration sit
   together; `core.encryption.encrypted_models()` finds every model that declares
   one, shared or tenant, and the two commands below cover it unchanged. A test
   fails when a model has a `*_ciphertext` binary column without the declaration.
2. **A central list in `core`.** One more file to edit, and `core` would name
   tenant models.
3. **A field that encrypts on save.** Decryption hides in attribute access, every
   `.values()` and log of the instance becomes a question, and re-encryption still
   needs the key id.

### Changing the key

1. **Two slots, `PULSE_SECRETS_KEY` and `PULSE_SECRETS_KEY_PREVIOUS`, then
   `reencrypt_secrets`** (chosen): one change at a time, a command that moves every
   token and says how many are left, and a check that proves the old key can go.
   Cost: a second change cannot start before the first is finished.
2. **A list of keys, newest first.** Any number of changes overlap. Cost: old keys
   tend to stay in the list for ever, and nothing says when one may go.
3. **Re-encrypt lazily, on the next write of each row.** No command. Cost: a row
   nobody changes keeps the old key, so the old key can never be removed.

### Whether an API key may manage destinations (the ticket does not say)

1. **Never** (chosen, in the endpoints' change, `KEY_NEVER` in `orgs.policy`):
   until routes, every destination receives every alert of the organization, so
   a leaked key that may create one copies every incident to its holder's URL;
   a URL change asks for a password, which a key does not have. Cost: destinations
   cannot be provisioned from code.
2. **As the key's role allows.** Provisioning from code works. Cost: the leak
   above, and a URL change a key could not finish.

### How the private-host allow list is passed

The outbound path takes the allow list as an argument (`allowed_private_hosts`),
so checks and destinations each pass their own. A `str` passed by mistake would
allow every name made of its letters.
1. **A runtime check** (`isinstance(value, str)` raising). Catches it in every
   caller, at run time only, in code that runs on every request.
2. **The type `Set[str]`** (chosen): mypy refuses a `str` or a list at the call,
   before it runs; callers pass `frozenset(settings...)`. Cost: Django settings
   are untyped, so mypy cannot see what a caller reads from them: each caller
   converts with `frozenset(...)` where it reads the setting. The client passed in is checked at run
   time instead (no redirects, no proxy variables, `ValueError`), because its
   type cannot say that.

## Decision

- **Encryption** (`core/encryption.py`, bytes in, bytes out): `seal` encrypts with
  `PULSE_SECRETS_KEY`; `unseal` opens with it or `PULSE_SECRETS_KEY_PREVIOUS`, and
  raises `CannotDecrypt`, which never carries the token; `reseal` moves a token to
  the current key. Each token is stored with its `key_id`, the first 8 hex
  characters of the key's SHA-256. The keys are read on each call, so nothing is
  cached across a key change. `core/encryption.py` imports no Pulse app, so the
  MFA secrets of a shared app can use it too.
- **Settings.** `PULSE_SECRETS_KEY` is required; a missing key stops the process
  at import, a value that is not a Fernet key at start (`pulse.E026`).
  `PULSE_SECRETS_KEY_PREVIOUS` is blank by default, and refused at start when set
  and not a Fernet key (`pulse.E027`). Neither value is ever printed. A key
  counts only as base64 writes it, 44 characters and nothing else: Fernet's own
  decoder drops what is outside its alphabet, so a key with a space, a dot or a
  line break would open the same secrets while comparing as another value. With
  `DEBUG` off, a placeholder key the repository has published (development's,
  and those CI, the start checks' test and the load test used before they made
  a key per run) is refused in either setting (`pulse.E033`): anyone can open
  what it seals. A warning was the other option; it would let an installation
  copied from `.env.example` run with secrets anyone can read.
- **The table** `destinations`, in each organization's schema: `scope`
  (`organization`, `personal`, `resource`; only `organization` is served until
  personal and monitor destinations), `membership_id` for a personal one (no
  foreign key across schemas), `name`, `type` (`webhook`, `slack`, `email`),
  `config` (only what may be shown: the shown URL or the address), `status` and `status_reason`, `credentials_ciphertext` and `key_id`,
  `secret_created_at`, `created_at`, `deleted_at` and `purge_after`. The database
  holds the rules: `uq_destination_org_name` and `uq_destination_personal_name`
  (partial, live rows only), `ck_destination_personal_membership`,
  `ck_destination_type`, `ck_destination_scope`, `ck_destination_status`,
  `ck_destination_credentials` (a token and its key id exactly for the types that
  have credentials), `ck_destination_deleted` and `ck_destination_name_not_blank`.
  The migration adds a table only, so the previous release runs on it (ADR 0041).
- **Credentials** (`notifications/secrets.py`): a JSON object, `{"url", "secret"}`
  for a webhook and `{"url"}` for Slack, sealed as one token; email has none. A
  webhook's signing secret is `whsec_` and 32 random bytes in base64 (URL-safe and
  without padding until [ADR 0074](0074-standard-webhooks.md)).
- **Re-encryption** (`manage.py reencrypt_secrets`, `make reencrypt-secrets`):
  public first, for shared models, then every organization oldest first, whatever
  its state. Batches of 500 rows, each its own transaction, under
  `FOR NO KEY UPDATE` with a 2 s lock wait bound, so a change made meanwhile on
  another connection is read under the lock and never written back over. A row
  neither key opens is logged at ERROR with its organization's public id, model
  and id, passed over, and the run exits 1. Each batch that moved secrets writes
  its operator log entry (`secrets.reencrypted`, the batch's count and the new key
  id) in its own transaction, as ADR 0044 asks: a run stopped partway has an entry
  for every row it moved. One entry per organization after its batches was the
  other option, with fewer entries; a run stopped between a commit and that entry
  would have left moved rows unrecorded. Idempotent: a second run moves nothing, and an interrupted run is finished by
  the next.
- **The check** (`manage.py check_secrets`, `make check-secrets`): opens every
  token with the configured keys, read-only, and exits 1 naming each one that
  does not open.
- **The restore** (amends ADR 0029): `make restore-check` restores into
  `<db>_restore_check` and keeps it (`backup.py check --keep`), runs
  `check_secrets` there in the api image, which holds the key, then drops it
  (`drop-check`) whatever that step answered, and fails when any secret does not
  open. The backup image never receives a Pulse key.

## The endpoints

`/t/<slug>/destinations/` (list, create), `deleted/` (the restorable ones),
`<id>/` (read, `PATCH`, `DELETE`) and `<id>/restore/`. Only `scope=organization`
rows are listed or found.

- **Who.** The owner and admins (`manage_destinations`, in `orgs.policy`). A
  member gets `403` `role_not_allowed` first, before an unknown id's `404` and a
  bad body's `400`, on every route, the lists too: the receivers of an
  organization's alerts are as sensitive as its people and its keys. An API key
  gets `403` `key_not_allowed`, whatever its role (the option above).
- **Types as strategies** (`notifications/strategies.py`): each type validates its
  own fields and returns what may be shown (`config`), what is sealed
  (`credentials`) and, for a new webhook, its signing secret. A field of another
  type, or a `type` the strategies do not know, is a `400` naming it. Email is
  refused on `type` while mail is off (ADR 0045).
- **URLs.** At most 2048 characters, `http` or `https`, a host, no user or
  password, then judged by `core.ssrf` like a monitor's URL but against
  `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`, never monitors' list: a host allowed
  to be checked is not thereby allowed to receive alerts. Judged before any
  transaction, on create and on every new URL, so no row lock waits on DNS. A
  Slack URL must start with `PULSE_SLACK_WEBHOOK_BASE` and have exactly three
  alphanumeric parts after it, no query.
- **Shown, never again.** A webhook's URL shows as its scheme, host and a
  non-default port (`https://hooks.example.com/…`) and a Slack URL as its team and
  channel; two of one host or channel are told apart by their names, which are
  unique (amended 2026-12-25). The
  webhook's signing secret is answered once, in the `201`, with
  `Cache-Control: no-store`; logs carry the id and the type only.
  `secret` is in every `201`, `null` for Slack and email: every answer field is
  required (`answer_fields_required`), so present-and-null is the shape the
  schema can state.
- **A recent password** for a new `url` or `to`, after the `404` and after the new
  value is judged, so a bad URL is a `400` whatever the password's age; and for
  `DELETE`, before anything (it is the route's own check, as on other deletes).
  Creating and restoring need one too, before the body or the id is read, and so
  does a `PATCH` that switches an inactive destination back on: each adds a live
  receiver of every alert, as a new URL does, where the ticket asked it only for
  the URL. The owner's decision, 2026-12-14: anything that adds a live receiver
  needs the password. Without it, someone at an admin's unlocked laptop could add
  their own webhook, or switch back on one an admin turned off after a leak. The
  other option, the ticket's text alone, kept fewer prompts for admins. Renaming,
  or switching `status` off, needs none. A webhook keeps its secret when its
  URL changes; `type` never changes (`400`). A new URL for a webhook whose
  sealed credentials no configured key opens is a `409` saying to delete it and
  create it again: its secret cannot be kept, and minting a new one in a `PATCH`
  would break its receiver unannounced. A Slack destination keeps nothing of its
  old credentials, so a new URL repairs it. Name and status still change, and
  `make check-secrets` names such rows. Whether a URL changed is decided on the
  URL itself, opened under the row's lock, not on what is shown of it, which
  every URL of one host shares.
- **Delete** stamps `deleted_at` on the database's clock and `purge_after` that
  plus `PULSE_GRACE_DAYS` (30, at most 90; one grace period for every soft
  delete, ADR 0048). **Restore** works until `purge_after`,
  as it was (an inactive one stays inactive); a live destination holding the name
  makes it a `409`. Names are unique among live rows (`uq_destination_org_name`);
  two changes at once are decided by that index and the row lock
  (`FOR NO KEY UPDATE`), and the loser reads the winner's result.
- **Audit.** Each change writes `destination.created`, `.updated`, `.deleted` or
  `.restored` with `name`, `type`, `status` and `config` only, and an update that
  replaced sealed credentials with `credentials_changed` too; a `PATCH` that
  changes nothing writes nothing and saves nothing.
- **Paging.** By id after the last seen (`?after=`, `?limit=`, ADR 0011).

## Not done here

- **Sending**: built by ADR 0054 (amended below). Its rule, set here: a
  destination's request goes only through `core.outbound` (`outbound.client()`
  and `judged_request`), never through a client of its own, so every alert is
  judged at send time against the destination allow list, follows no redirect and
  ignores proxy settings, as checks do.
- The personal and monitor layers; caps per organization. Each has its ticket.
  Rotating a webhook's secret: built, [ADR 0068](0068-secret-rotation.md). Purging rows past `purge_after`: built,
  [ADR 0059](0059-purge.md) (amended 2026-12-15).

## Consequences

- A dump holds ciphertext for every webhook URL, webhook secret and Slack URL;
  the shown host, Slack's team and channel ids and email addresses stay readable.
- The key is kept apart from the dumps (docs/CONFIGURATION.md, "The secrets key"); a restore
  needs it (docs/RESTORE.md).
- A key change is: the new key current, the old one previous, a restart,
  `make reencrypt-secrets`, then the previous key blank and a restart.
- `ck_destination_credentials` refuses a token without its key id, so every token
  can be traced to the key that sealed it.

## Known limits

- One installation key opens every organization's credentials: whoever holds the
  key and a dump reads them all (SECURITY.md, "What is still open").
- Losing every copy of the key makes every webhook and Slack destination
  unusable: they must be entered again, with new webhook secrets for their
  receivers.
- Nothing Pulse shows says which of two URLs of one host a destination holds: its
  name does, or a test sent to it (`POST .../ping/`).
- `make restore-check` uses one fixed database name: two runs at once collide, as
  before; the second step adds nothing to that.
- An admin can make Pulse mail any address, within the mail limits (SECURITY.md).
- Creating or changing a destination waits for DNS without a timeout of its own,
  as a monitor's URL does (ADR 0015).
- `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` trusts a name on any private address
  but those of [ADR 0071](0071-addresses-no-allow-list-opens.md), and nothing stops an
  operator listing `api` there (the README warns), until private hosts are granted
  per organization.
- A deleted destination past `purge_after` is deleted by the purge when no
  delivery names it; otherwise it is emptied (no secret, key id or
  configuration; `purged_at` set, `ck_destination_credentials` allowing it) and
  kept by name, type and scope for the delivery log until none does
  ([ADR 0059](0059-purge.md)). No delivery is deleted before the deliveries'
  retention (ticket 61), so until then an emptied destination stays. Its deliveries stay, their error text
  and their attempts' shown targets cleared; its audit entries keep `config`.

## When to revisit

- A key management service becomes available: envelope encryption with a key per
  organization instead of one key in the environment.
- A paging channel is required (PagerDuty, Opsgenie): one more strategy.
- Email destinations take any address unconfirmed: confirm addresses with a code
  once signup is open to the public again, or when one organization's alerts are
  seen reaching a mailbox that did not ask for them.
- Private hosts are granted per organization: both allow lists give way to those
  grants, and the destination list stops trusting a name for everyone.
- acksession wants to provision destinations from code: API keys with a narrower
  action than managing every destination, once routes limit what one receives.
- Re-encryption takes longer than a maintenance window (a batch count or a run
  time in its output): run it per organization, or in the background.

## Amended 2026-12-14: sending ([ADR 0054](0054-delivery-per-destination.md))

- Each strategy also sends: `send(destination, credentials, message, delivery, *,
  timeout)` returns an `Outcome` (sent, final or temporary, with a reason code).
  Webhooks send through `core.outbound` as set above; Slack and email follow.
- A new URL or address, or a delete, answers 409 `open_incidents` with `count`
  while the destination has open incidents, unless the request carries
  `?confirm=true`: their endings would go to the new address, or nowhere.
- Deleting a destination, or setting it `inactive`, skips its pending deliveries
  in the same transaction; restoring or reactivating it brings none back.

## Amended 2026-12-25: no URL fingerprint

A destination was shown, logged and audited with `url_fingerprint`, the first 8 hex
characters of its URL's SHA-256. Whoever reads one can test guesses of a short token
against it offline.

| Option | Gives | Costs |
|---|---|---|
| Keep it | tells two URLs of one host apart | a guessable token can be confirmed, wherever the value was copied |
| Key it (HMAC) | the same, not testable without the key | a key to keep, and every value changes with it |
| **Remove it (chosen)** | nothing to guess; no key | two webhooks of one host are told apart by name only |

Names are unique among an organization's live destinations, so they already tell two
apart. The field is in no release (v0.2.0 has no destinations), so removing it needs no
deprecation (ADR 0041). `notifications.0009` takes it out of the stored `config`.

When to revisit: customers cannot tell which URL a destination holds and a test
message does not settle it.
