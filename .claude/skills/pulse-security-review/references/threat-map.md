# Threat map: SECURITY.md and the ADRs, mapped to the code

Each area: the property and where the code keeps it, **held by** (the tests that fail without it), and **look for**
(what a diff can break). When the code and this map disagree, neither wins by itself (AGENTS.md, "Where the truth is"):
it is a finding, and a property the code lacks may be a bug in the code.
Most diffs touch 2 to 4 areas; every area still gets its line.

Which paths need a security review is decided by `../../pulse-review/scripts/sensitive-paths.txt`, the one list; this
table only says which areas a path concerns. A path on that list that no row names is still reviewed, under area 11 if
nothing else fits.

| The diff touches | Areas |
|---|---|
| `orgs/middleware.py`, `orgs/tenancy.py`, `orgs/lookup.py`, `orgs/template.py`, `orgs/schemas.py`, `orgs/tenant_urls.py`, `config/urls*.py`, a schema switch | 1, 3 |
| `orgs/policy.py`, `orgs/permissions.py`, `orgs/members.py`, `orgs/invites.py`, a write in `*/services.py`, a new route | 2, 3 |
| A new or changed error, status, list, or lookup by email or slug | 3 |
| `core/ssrf.py`, `core/own_services.py`, `core/outbound.py`, `monitors/clients.py`, `checks.py`, `validators.py`, `alerting.py`, `routing.py`, `core/mail.py`, a new outbound call | 4 |
| A field that could hold a credential, URL fields, `core/logs.py` | 5 |
| `core/encryption.py`, `orgs/sealed.py`, `reencrypt_secrets.py`, `check_secrets.py` | 5 |
| `notifications/` | 1, 2, 4, 5, 8 |
| `orgs/invite_mail.py` | 3, 4, 5 |
| `orgs/models.py`, `orgs/releases.py`, `orgs/purge.py`, `orgs/checks.py`, `orgs/onboarding.py` and its commands, `orgs/slug_holds.py`, `orgs/slugs.py`, `hold_slug.py`, `restore_organization.py`, `purge_dry_run.py`, `monitors/purge.py`, `monitors/retention.py` | 1, 12 |
| `audit/`, `orgs/operator_log.py` | 1, 5 |
| `core/exception_handler.py`, `core/views.py`, `monitors/state.py`, `monitors/status_page.py`, `monitors/status_figures.py` | 3, 10 |
| `core/system_checks.py`, `core/startup.py`, `core/management/commands/flush_redis.py`, `config/env.py`, `.dockerignore`, `.grype.yaml`, `docs/DEPLOY.md` | 11 |
| `accounts/`, `make end-sessions`, `make recovery-proof` | 6, 7 |
| `apikeys/`, `orgs/limits.py`, `orgs/throttling.py` | 2, 5, 6, 7 |
| `core/throttling.py`, `core/ratelimit.py`, the `ratelimit` cache | 7 |
| `*/tasks.py`, `orgs/worker.py`, `monitors/locks.py`, `config/celery.py`, cache keys | 8 |
| Raw SQL: `core/db.py`, `monitors/uptime.py`, `monitors/breakdown.py`, `monitors/daily.py`, `monitors/estimates.py`, `monitors/folding.py`, `monitors/intervals.py`, `monitors/reliability.py`, `monitors/report_sums.py`, `monitors/status_figures.py`, `monitors/timeline.py`, `connection.cursor`, `RawSQL`, `extra()`, `psycopg.sql` | 9 |
| `core/middleware.py`, `core/deprecation.py` (headers added to answers: `Deprecation`, `Sunset`, `Link`; a log line per use of a deprecated operation or parameter, with the membership id or the API key's id and prefix, never the key) | 3 (a non-member's 404 stays an unknown slug's, headers included); logs (ids only, never a parameter's value) |
| `core/docs.py`, CORS headers, the status API, templates | 10 |
| `core/pipeline.py` (`/ready/pipeline`: an anonymous path over every organization's schema, the metrics token's comparison, `Verdict.reason` kept out of answers; no value an organization can write may move a signal) | 1, 3, 5, 7 |
| `requirements*.txt`, Dockerfiles, `compose*.yaml`, `deploy/` (`deploy/release`'s image verification), `.github/`, `gunicorn.conf.py`, `.env*.example`, `config/settings.py`, `pyproject.toml`, `.pre-commit-config.yaml`, `.gitleaks.toml`, `.gitignore`, `.claude/agents/`, `.claude/settings.json`, `.mcp.json`, `.claude/skills/*/scripts/`, `.claude/skills/pulse-review/`, `.claude/skills/pulse-security-review/`, `.claude/skills/pulse-workflow/`, `AGENTS.md`, `CLAUDE.md` | 11 |
| `backup/`, `docs/RESTORE.md`, the restore targets in `Makefile`, `*/migrations/*`, `migrate_all.py`, preflight, `core/migration_operations.py` | 12 (and 1 for migrations) |
| A guard test in `sensitive-paths.txt` | Whatever property it holds: did it get weaker? |

## 1. Tenant isolation (ADR 0026; SECURITY.md 2)

A request under `/t/<slug>/` reads and writes only that organization's schema, and only for an active member;
background work runs in the schema its message names. Kept by `orgs/middleware.py`, `IsMember`, `orgs/tenancy.py`,
`orgs/worker.py` and the schema-prefixed default cache.

A schema dropped by the purge fails closed (ADR 0059 Part 4): no tenant table in `public` (`pulse.E042` at start,
read again before each `DROP SCHEMA`), so a statement left in the schema fails; the middleware's `process_exception`
and `OrganizationTask` answer the unknown slug's 404 or stop the task, after `orgs.lookup.gone_under` reads `public`.

- **Held by**: `tests/orgs/test_every_route.py`, `test_tenancy.py`, `test_task_schemas.py`, `test_after_commit.py`,
  `test_alerts_per_organization.py`, `test_organization_purge_races.py` (all in `tests/orgs/`); audit entries,
  `tests/audit/test_isolation.py`.
- **Look for**: a query in public that reads a tenant table, or the reverse; a schema switch outside `orgs.tenancy`
  (`check-tenant-boundaries.py`); Django's `on_commit` behind a `# noqa`; a task queued before commit or from the
  wrong schema; a hand-built key on the unprefixed `ratelimit` cache; a membership id written without
  `require_active_member` (the one exception, `api_keys.created_by_id`, may name an ended membership: written only by
  `create_key` after reading the caller again, checked by `api_key_creator_problems`); a route added to an exception list instead of the test's cases; a tenant app missing from
  `TENANT_APPS`; a `DROP SCHEMA` outside `orgs.purge` (or `drop_unclaimed`, or backup.py's restore-tenant undo without
  `ORGANIZATION_LOCK` and the public-tables check), or a migration of an organization's schema
  outside `migrate_all`'s `ORGANIZATION_LOCK`; a database error mapped to 404 without `gone_under`.

## 2. Object-level access inside an organization (ADRs 0014, 0035, 0036; SECURITY.md 2, 5)

Every member reads every monitor and team; the member list, invites, API keys, destinations and the delivery
  log are the owner's and admins' only; every change is decided by `orgs/policy.py`, by the organization role, then the team
role for a team action on a known team. An API key holds a role in the organization or in one team, and never does
an action of `KEY_NEVER` (people, keys, ownership and naming a contact by id, destinations, deleting the organization, anything that needs a recent password), whatever its role (ADR 0039).

- **Held by**: `tests/orgs/test_policy.py` (the table written twice, `KEY_NEVER` written twice, every action placed
  for keys, every sensitive route's action in `KEY_NEVER`), `test_route_actions.py` (each changing route × six people
  and five keys), `tests/apikeys/test_keys_through_the_api.py`, `tests/monitors/test_monitors_of_another_team.py`,
  `test_mass_assignment.py`, `test_maintenance_limits.py`, `test_public_since.py`.
- **Look for**: a write path that does not call `require`, or calls it with an action the view chose; a check only
  before the lock, where the role can change meanwhile; a role compared outside `policy.py`; a serializer field that
  lets the body set `contact`, `team`, `role`, `is_public` or an id the caller does not own; a new `Action` missing
  from a table or the tests; a "members only" read added outside the read function; a view that reaches a key
  through `request.user` instead of `current_actor` / `current_key`; a new action about people or keys left out of
  `KEY_NEVER`.

## 3. What answers reveal (`disclosure-order.md`)

A non-member cannot tell a real organization's 404 from an unknown slug's; inside, a caller learns about its people
only what their role already shows.

- **Held by**: `tests/orgs/test_response_contract.py`, `test_every_route.py`, `tests/teams/test_team_members.py`,
  `tests/orgs/test_invites.py`.

## 4. Outbound requests: SSRF (ADR 0015; SECURITY.md 3)

A request to a URL a customer gave goes through `core.outbound.judged_request`: one lookup judged by `core.ssrf.safe_address`
with the caller's allow list, a connection to that address with the name in `Host` and SNI, no cookies, no redirects,
no proxy variables (`core.outbound.client()`). For checks, only
`PULSE_ALLOWED_PRIVATE_HOSTS`, from the environment, names a private host; every organization shares it, so
`.env.production.example` leaves it empty. No list opens loopback, link-local, a cloud's metadata service or Pulse's own
Postgres and Redis (`GRANTABLE`, `PLATFORM`, `core/own_services.py`; ADR 0071). Mail goes only to the operator's relay (`PULSE_EMAIL_HOST`), which no API
call changes, so the guard does not judge it; a recipient is one plain address and no value adds a header
(`core/mail.py`).

- **Held by**: `tests/core/test_outbound.py`, `tests/core/test_own_services.py`, `tests/core/test_imports.py`, `tests/monitors/test_ssrf.py`; every other
  test resolves through the fake `dns`; mail, `tests/core/test_mail.py`.
- **Look for**: a new outbound call that skips `judged_request`, resolves the name again, or uses another client; a
  caller passing another feature's allow list;
  redirects or `trust_env` turned on; a user-supplied host or port reaching any HTTP client; an allow-list the API can
  extend.

## 5. Credentials and secrets (SECURITY.md "Secrets"; ADR 0036)

No credential is readable by members or written to logs; monitor URLs hold no user or password; later credential
fields are write-only; tokens never in a URL's path or query (mailed links carry them in the
  fragment, ADR 0050); Pulse's own secrets only from the environment; destination credentials and TOTP secrets are
  sealed in the database with `PULSE_SECRETS_KEY`.

- **Held by**: `tests/monitors/test_url_credentials.py`, `tests/core/test_request_id.py` (no password, token, key or
  query string in any log line), `tests/apikeys/test_never_shown.py` (a key shown once, its hash never),
  `tests/apikeys/test_gitleaks_rule.py`, `tests/accounts/test_sessions.py`, `tests/orgs/test_invites.py`,
  `test_joining.py`, `tests/audit/test_no_secrets.py` (no secret or its sha256 in audit entries or operator events),
  `tests/core/test_mail_smtp.py` (no address, content or relay login in a log line), CI's `compose` job
  (`.github/database_log_smoke.py`: Postgres's own log holds no value of a refused write).
- **Look for**: a token, key or password in a URL or query parameter; a log call with a body, header or token; a
  credential returned by a serializer (an API key's `key` outside the 201 that makes it, or its `key_hash`); an alert
  payload with a secret; a secret default in `config/settings.py` or `.env.example`; a real-looking value in a test;
  `detect-private-key` or gitleaks bypassed, or an allowlist in `.gitleaks.toml` / `.gitleaksignore` other than one
  exact value or fingerprint (the documented example key; the empty `PULSE_JWT_SECRET=` pair, scoped to
  `.env.production.example`), or one applied by path alone (`gitleaks dir` then skips the whole file).

## 6. Authentication and sessions (ADRs 0013, 0030; SECURITY.md 1, 8)

Every endpoint needs a token unless it is a `PublicAPIView`; HS256 with the algorithm and required claims fixed
(`accounts/tokens.py`); the session checked on every request; a refresh token works once, and its reuse ends the
session; sensitive actions need a password typed in the last 5 minutes, and for an account with a second factor a
code typed for the same token (`mfa_time`, ADR 0056); `sessions.mfa_at` says whether a session proved the factor.

- **Held by**: `tests/accounts/` (`test_authentication.py`, `test_refresh_race.py`, `test_reauth.py`,
  `test_recent_password.py`, `test_logout.py`, `test_session_limit.py`, `test_mfa_enrol.py`, `test_mfa_reauth.py`,
  `test_mfa_secrets.py`, `test_mfa_login.py`, `test_mfa_races.py`), the public routes in the every-route test,
  and for API keys `tests/apikeys/test_authentication.py`, `test_key_races.py` (a revoke on another connection ends
  the key's next request) and the globex key caller in the every-route test (401 on every acme route).
- **Look for**: a new `PublicAPIView` or `permission_classes = []`; the algorithm read from the token; a claim no
  longer required; a refresh that does not rotate; a sensitive account route without `sensitive(...)`, or an
  organization action or use missing from `orgs.policy.RECENT_PASSWORD` or not asked for (`ActionsByMethod.uses`,
  `policy.require_recent_password`); a session check
  skipped for speed; a failure event written inside a transaction a 401 rolls back (keep `non_atomic_requests`); a
  code checked outside `accounts.mfa.spend` (a TOTP step accepted twice, a recovery code spent without its
  conditional `UPDATE`); `pyotp` imported outside `accounts/mfa.py` (ruff TID251 refuses it); a TOTP secret, URI,
  recovery code or login challenge in a log, event or error; a login challenge that outlives a password change or
  works twice (`accounts/challenge.py`, `cache.delete` under the person's lock).

## 7. Rate limits and guessing (ADR 0016; SECURITY.md 4)

Per client address, with wrong passwords counted per email at `/login` and per session at `/reauth`, and wrong
second-factor codes per account for the hour by every route together (`accounts.mfa.count_attempt`, fail closed);
`X-Forwarded-For` ignored unless `PULSE_NUM_PROXIES` says a proxy is in front, and believed then only because the
api is published on the host's loopback (ADR 0042). With Redis down, or refusing writes, no limit stops (ADR 0067):
one on guessing refuses with 503 (`fixed_window` inside `fail_closed`), any other is counted in the process
(`or_in_process`, read back with `peek_or_in_process`); `core/redis_guard.py` decides when Redis is skipped.
An operator-issued recovery proof (`accounts/recovery.py`, ADR 0016 amended 2026-12-10) skips the per-email count
only: the per-address throttle runs first, the password is always checked, at most 3 attempts per proof, each
claimed by one `UPDATE ... WHERE attempts < 3` committed before the check; any proof that is not live for that email
makes an ordinary login.

API keys are counted per key and per organization when the key is authenticated, before permissions
(`apikeys.services.count_request`, limits from `orgs/limits.py`), and a
well-formed key that is no usable key counts against its address (`badkey:<address>`), read with `peek_or_in_process` before any
lookup.

- **Held by**: `tests/accounts/test_guessing_limit.py`, `tests/core/test_rate_limit.py`, `tests/core/test_docs_routes.py`,
  `tests/accounts/test_recovery.py`, `tests/accounts/test_recovery_race.py`, `tests/accounts/test_issue_recovery_proof.py`,
  `tests/apikeys/test_authentication.py`, `tests/apikeys/test_counting.py`, `tests/core/test_redis_guard.py`,
  `tests/test_without_redis.py`.
- **Look for**: a new route with no throttle or the wrong one; a count keyed on something the client chooses; a schema
  prefix added to the rate-limit key (one count per organization); a limit that fails open, or is written in one place
  and read in another; a recovery proof's
  attempts read and then written, or counted after the password check; a proof that skips anything besides the
  per-email count, or is spent outside the session's transaction or before the person's row lock; the proof in a log
  line, an answer or a stored column other than its sha256; a route that issues or lists proofs; a key
  lookup before the address's failures are read; a limit literal outside `orgs/limits.py`.

## 8. Redis and Celery (ADRs 0005, 0006, 0008, 0021)

Redis reachable only inside the stack; tasks carry their schema and a message naming an unknown one fails; locks
released only by their owner; alerts are deliveries to each destination, a webhook's signed as Standard Webhooks says
(`webhook-signature: v1,`, HMAC-SHA256 of the id, the time and the body with the destination's own secret, ADR 0074),
claimed under a lease, delivered at least once (ADR 0054).

- **Held by**: `tests/orgs/test_task_schemas.py`, `tests/monitors/test_locks.py`, `test_alerts.py`,
  `tests/notifications/test_deliveries.py` (the claim, the lease, the retries), `test_webhook.py`, `tests/config/test_celery_call.py`.
- **Look for**: a task argument that is a whole object or a secret (messages sit in Redis in clear); a task that
  trusts a schema or id from its message without the worker's check; a lock released without its token; a result
  backend turned on; an unsigned webhook payload; a Redis port published outside the compose network.

## 9. SQL (SECURITY.md 6)

Values are bound parameters; identifiers go through `psycopg.sql.Identifier`.

- **Held by**: `tests/monitors/test_sql_injection.py`.
- **Look for**: a value or name formatted into SQL text (f-string, `%`, `.format()`, concatenation) reaching
  `cursor.execute`, `RawSQL`, `extra()` or `.raw()`; an `order_by` or filter key from the request without an
  allow-list; a schema name not from `orgs/schemas.py`. `check-tenant-boundaries.py` lists only an `execute()` whose
  first argument is built in place. List every raw-SQL call site in the changed Python files with
  `python3 .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py --changed <base> <sha>`, then read each call and where its SQL is built
  (`pulse-tenancy`, "Before review").

## 10. Browser-facing answers (ADRs 0027, 0028; SECURITY.md 7)

CORS only on the public status API (`*`, never credentials); the docs pages public, under a CSP with no inline script
and no cookie, their files served by Pulse; errors are JSON; member lists and invites send `no-store`.

- **Held by**: `tests/monitors/test_status_cors.py`, `tests/core/test_docs_routes.py`, `test_error_answers.py`,
  `test_openapi.py` (made-up examples).
- **Look for**: CORS headers on a non-public route; `Allow-Credentials`; a template that marks input safe; a CDN
  script; a cookie on a public page; an example with a real-looking token or host.

## 11. Infrastructure and supply chain (ADRs 0019, 0020, 0032, 0043; SECURITY.md "Dependencies and images")

- **Held by**: `tests/test_supply_chain.py` (actions by commit, base images by digest, Dependabot covers every
  manifest, dated exceptions, the audit reads both files, the release's attestations), `tests/test_release_workflow.py`
  (only `build` and `promote` write packages, candidates pulled by digest only, `promote` only on a tag, `build` on a
  dispatch from `main` only), `tests/test_promote_images.py` (a version's tag never moves, both images judged before
  a write, a registry error never read as "no tag"), CI's pip-audit and Grype steps; `tests/test_image_scan.py` for the weekly
  `image-scan.yml` (a scan that did not finish never green, `report` the repository's only `issues: write`, no
  `pull_request` trigger, values from images inert in issues and in the log, the release's own `compose.yaml`).
- **Look for**: an action by tag, or a commit whose `# vX.Y.Z` comment is not that release; a `FROM` or compose
  `image:` without its digest, or a digest from a platform rather than the index; a `.grype.yaml` entry or
  `--ignore-vuln` line (dated at most 30 days ahead, with a reason, after the ways back in DEBUGGING.md); the scan's
  `only-fixed`/`severity-cutoff` loosened, `fail-build: false`, `continue-on-error`, an `if:`, a `||` after the
  audit, or the step moved off a job (in `image-scan.yml` the Pull and Grype steps carry `continue-on-error` by
  design: there the gate is the classify step right after them, which must have neither; a second `issues: write`, a
  `pull_request` trigger, a `${{ }}` inside a `run:`, or a scanner value printed or posted without `_code`); a Dependabot entry without its `cooldown`; the audit given one
  requirements file; `insecure-external-code-execution: allow`; a Dependabot ignore that hides more than a deliberate
  major; `sbom` or `provenance` dropped from the release, or a build arg or secret that `mode=max` would publish; a new
  use of `DJANGO_SECRET_KEY` without SECURITY.md's rotation steps changing (`tests/accounts/test_secret_key_rotation.py`).
- **Look for** in the images (ADR 0043, amendment 2026-12-17): a download by URL without `ADD --checksum`; restic's
  build fetching modules unchecked (`GOFLAGS=-insecure`, `GONOSUMDB`, `GOSUMDB=off`, `GOPROXY=direct`, `GOINSECURE`);
  a `go get` that moves a module below what restic's `go.mod` requires; an `apt-get` line in the runtime image that
  upgrades more than the named packages at their fixed versions, or stays after the digest carries them.
- **Look for** also: a new or bumped dependency (needed, maintained, pinned like the rest, the runtime/dev split kept); a
  Dockerfile that runs as root or copies secrets (`.dockerignore` keeps the root `.env` out); a compose port on `0.0.0.0`
  that should be `127.0.0.1` (a production host has no exception; the api's above all: with `PULSE_HTTPS` it believes `X-Forwarded-Proto`, with
  `PULSE_NUM_PROXIES` above 0 `X-Forwarded-For`); a production floor below Docker Engine 28.3.3 (loopback publishes
  reachable from the host's network segment); a container of Pulse's other than api put on `pulse_edge`, anything outside Pulse on `pulse_default` or
  `pulse-targets`, or api or worker back on
  `pulse-targets` in `compose.release.yaml`; a Pulse image in the overlay without its `@${PULSE_DIGEST:?…}`, or
  `deploy/release` taking a digest or an image's name (lower case, ending in `/<image>`, unless a mirror's
  `PULSE_REGISTRY`) from anywhere but the release's `release-images.txt`, the committed
  `deploy/releases-without-metadata.txt` or its own record, putting an unchecked `.env` value in a URL or command, or
  running Compose before both images passed (ADR 0053, amended 2026-12-18); a Pulse service without its
  memory limit in the overlay;
  `.env.production.example` gaining a default secret, `DEBUG` on, a demo host or an active `COMPOSE_PROFILES`;
  a release tag built from a commit outside `main`; a health
  check that asks `/ready` (ADR 0018); a silenced deploy check beyond `security.W005` and `W021` (ADR 0042); broader CI permissions (only `build` and `promote` in `release.yml` have
  `packages: write`; a candidate pulled by tag instead of digest), `pull_request_target`, a secret echoed in a step; a new setting without a start-up bound; a reviewer agent's
  `disallowedTools` narrowed; a ruff banned API, a pre-commit hook, a review script or `sensitive-paths.txt` loosened; a review step or an `AGENTS.md`
  rule dropped or weakened.

## 12. Backups and restore (ADRs 0029, 0052; SECURITY.md "In the backups", "Off-site", "In a restore")

Dumps hold every organization's data and password hashes; only the `backup` service mounts them (0700/0600), with the
database login only. A restore names an organization by public id, overwrites nothing, acts only with `CONFIRM=yes`;
after a full restore, sessions end and Redis is cleared.

- **Held by**: `backup/test_backup.py`, `tests/orgs/test_backup_shared_tables.py`, `test_backup_locks.py`.
- **Look for**: a new table a single-organization restore must bring back or leave out (invites were one); a new
  secret given to the backup service; a restore step without `CONFIRM=yes` or its undo; a migration that changes
  what a dump restores. A restore brings back API keys revoked since the dump: docs/RESTORE.md's step to revoke them
  again (from the `api_key_revoked` lines) must stay.
- **Off-site copies**: the storage's secrets live in `.env.backup`, which only `backup` reads
  (`tests/test_project_files.py`); restic gets them through its environment, never argv. Look for: a name added to
  `RESTIC_BACKEND` that holds a secret but escapes `SECRET_NAME`, so `redact` misses it; a key file written into the
  `backups` volume or left after the call; ssh without `StrictHostKeyChecking=yes`; an off-site failure that removes,
  changes or counts a local dump as failed; a command that writes to the repository without being documented as such
  (drills use a login that cannot change the copies).
