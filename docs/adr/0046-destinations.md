# 46. Destinations: generic delivery, channels as strategies, credentials encrypted

- Status: accepted; built in parts. The outbound path (ADR 0015, amended
  2026-12-14), the encryption, the `notifications` app and its table on
  2026-12-14; the endpoints in the next change, which adds its section below. The
  ticket's choices (three types, every credential encrypted, `scope`, one outbound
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

### What is encrypted (the ticket's options for webhook URLs)

1. **Webhook URLs encrypted like Slack's** (chosen, owner's review 2026-12-10): a
   token in a path or a query is protected in dumps and backups. Cost: admins see
   only the scheme, host and port and a fingerprint, and every send decrypts.
2. **In clear, with query values masked when shown.** A token in the path stays
   readable in every dump.
3. **Only the query encrypted.** Half a protection, two shapes to handle.

An email address is not a credential: it stays in clear, as personal data shown
only to those who manage destinations.

### The cipher

1. **Fernet from `cryptography`** (chosen): AES-128-CBC with HMAC-SHA256,
   timestamped tokens, rotation built in (`MultiFernet`), maintained and hard to
   misuse.
2. **AES-GCM by hand.** Smaller tokens; nonce handling would be ours.
3. **Postgres `pgcrypto`.** The key would travel in SQL and land in
   `pg_stat_statements` and the logs.

### How a model declares an encrypted column

1. **A declaration on the model**, `ENCRYPTED: ClassVar[EncryptedColumns]`, naming
   its ciphertext and key id columns (chosen): the column and its declaration sit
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
  `config` (only what may be shown: the shown URL and its fingerprint, or the
  address), `status` and `status_reason`, `credentials_ciphertext` and `key_id`,
  `secret_created_at`, `created_at`, `deleted_at` and `purge_after`. The database
  holds the rules: `uq_destination_org_name` and `uq_destination_personal_name`
  (partial, live rows only), `ck_destination_personal_membership`,
  `ck_destination_type`, `ck_destination_scope`, `ck_destination_status`,
  `ck_destination_credentials` (a token and its key id exactly for the types that
  have credentials), `ck_destination_deleted` and `ck_destination_name_not_blank`.
  The migration adds a table only, so the previous release runs on it (ADR 0041).
- **Credentials** (`notifications/secrets.py`): a JSON object, `{"url", "secret"}`
  for a webhook and `{"url"}` for Slack, sealed as one token; email has none. A
  webhook's signing secret is `whsec_` and 32 random bytes in URL-safe base64.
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

## Consequences

- A dump holds ciphertext for every webhook URL, webhook secret and Slack URL;
  the shown host, the fingerprints and email addresses stay readable.
- The key is kept apart from the dumps (README, "The secrets key"); a restore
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
- `url_fingerprint` is 32 bits of an unsalted SHA-256: it tells two URLs apart and
  does not hide a URL that can be guessed (the host is shown anyway).
- `make restore-check` uses one fixed database name: two runs at once collide, as
  before; the second step adds nothing to that.

## When to revisit

- A key management service becomes available: envelope encryption with a key per
  organization instead of one key in the environment.
- A paging channel is required (PagerDuty, Opsgenie): one more strategy.
- acksession wants to provision destinations from code: API keys with a narrower
  action than managing every destination, once routes limit what one receives.
- Re-encryption takes longer than a maintenance window (a batch count or a run
  time in its output): run it per organization, or in the background.
