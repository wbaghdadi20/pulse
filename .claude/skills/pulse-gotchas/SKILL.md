---
name: pulse-gotchas
description: The traps Pulse changes most often get wrong - migrations, tenancy, locks, roles, the order of answers, OpenAPI, tests, Celery, Redis and Python 3.14 typing - one line each with the rule, what catches it and where the how lives. Use first on every Pulse task, before planning, implementing or reviewing, and as the checklist a diff must pass ("what could go wrong", "what am I missing"). Not the how - each line points to the domain skill that holds it.
metadata:
  sources: [compose.yaml, pyproject.toml, .pre-commit-config.yaml, core/db.py, core/mail.py, core/system_checks.py, orgs/tenancy.py, orgs/policy.py, orgs/models.py, orgs/template.py, core/ssrf.py, core/outbound.py, tests/conftest.py, tests/orgs/test_every_route.py, docs/adr/0003-database-enforced-rules.md, docs/adr/0026-schema-per-tenant.md, docs/adr/0034-teams.md, docs/adr/0036-visibility-inside-an-organization.md]
  verified-at: f5cd26535af94633da1f29b2d7b8abb033a26f76
---

# Pulse gotchas

One line per trap. "Review" means nothing automatic catches it. The last column names the source and the skill that
holds the how.

| Trap | Rule | Caught by | Source, how |
|---|---|---|---|
| `manage.py migrate` (django-tenants' `migrate_schemas`) skips the template schema | `make migrate` (`migrate_all`); otherwise every signup answers 503 `TemplateNotReady` | 503 at runtime | ADR 0026; `pulse-data` |
| Django's `transaction.on_commit` runs in whatever schema the connection is in at commit | `orgs.tenancy.on_commit`, or a task's `delay_on_commit` | ruff TID251 | `pulse-celery` |
| `compose.yaml` fixes the project name `pulse` | In any other checkout, no `make` and no `docker compose exec`: they act on the main stack and the checkout it mounts. Run on the host against your own Postgres and Redis | Review | `pulse-testing` running.md |
| Tests keep their database (`--reuse-db`) | After a migration change, run once with `--create-db` | Wrong results only | `pyproject.toml` |
| An endpoint, field, message or example changed without the schema | Regenerate `docs/openapi.yaml` in the checkout you are changing; commit it in the same PR | CI "API schema is current" | ADR 0028; `pulse-django` |
| `core.db.delete_at_once` is one raw DELETE: no signals, no Django cascade | Only where every reference to those rows is `DB_CASCADE`/`DB_SET_NULL`, absent, or meant to refuse; never monitors | Review | ADR 0024; `pulse-data` |
| Deciding by role outside the table | Only `orgs.policy` (`allows`/`require`); each write service checks its own action | `tests/orgs/test_policy.py`, `test_route_actions.py`, `test_every_route.py` | ADRs 0035, 0036; `pulse-django` |
| A change with no audit entry | `audit.recording.record()` in the change's transaction, after its checks; the service's public function in `AUDITED` or `EXEMPT` of `tests/audit/test_guard.py`; an operator act through `orgs.operator_log.record()` | `tests/audit/test_guard.py` | ADR 0044; `pulse-django` |
| A new `Action` not placed for a second factor | In `orgs.policy.MFA_ACTIONS` (only owners and admins hold it) or in a team table, never both | `tests/orgs/test_mfa_policy.py` | ADR 0056 |
| A new `Action` not placed for API keys | In `KEY_NEVER` (people, keys, a recent password) or in the "keys may" set of `tests/orgs/test_policy.py`; a service that takes a `Membership` cannot serve a key: take the `Actor` | `tests/orgs/test_policy.py` | ADR 0039; `pulse-django` |
| A member's email shown in an answer | Through `orgs.serializers.shown_email(membership, self.context)`, the view passing `context={"request": request}`: a key gets `email` null, and without the request everyone does | `tests/apikeys/test_keys_through_the_api.py` (keys and a person) | ADR 0039; `pulse-django` |
| A non-member's 404 differs from an unknown slug's | Same status, body and headers (no `Allow`); never a 403 or 401 there | `test_response_contract.py`, `test_every_route.py` | ADR 0026 |
| Answer order inside an organization | 404 (the object), 400 (the body), then the role's 403, then an owner's or admin's `mfa_required`/`mfa_enrollment_required`, then `reauth_required`; on the organization's people the 403 comes first, but on the invite routes only the role's (the factor's after the body and the invite: `ActionsByMethod.narrowed`); for an API key, 403 `key_not_allowed` before `role_not_allowed` | `test_route_actions.py`, `test_response_contract.py` | ADR 0036; `pulse-django` |
| Resolving a customer's host twice, or calling it another way | Every request to a URL a customer gave goes through `core.outbound.judged_request` with the caller's allow list (it connects to the judged address; no redirects, `trust_env=False`, no cookies); checks on every attempt | `tests/core/test_outbound.py`, `tests/monitors/test_ssrf.py`, `test_checks.py` | ADR 0015 |
| Hand-made Redis keys have no tenant | Keys for `clients.redis_client()` carry `current_schema()`; the default cache prefixes the schema; `ratelimit` does not, on purpose | Review (tests use LocMem caches) | ADRs 0008, 0016; `pulse-celery` |
| Taking locks in another order | Organization row, invites, memberships by id, then the team row, then team member rows; re-read the caller under the first lock | Race tests, review | ADRs 0034, 0040; `pulse-data` |
| `Organization.objects.active()` leaves deleted organizations out | `any_state()` where every organization must be seen (operators, migrations, the checkers in `tests/conftest.py`); routing, serving and loops over organizations use `active()` | `tests/orgs/test_lookup.py`, `tests/orgs/test_deleted_organization_rules.py` | ADR 0061; `pulse-tenancy` |
| `Monitor.objects` hides deleted monitors; a join through `monitor__` does not | `Monitor.all_objects` only where a deleted monitor is wanted (team deletion, `contact_problems()`, the purge); a query through `monitor__` that must leave them out says `monitor__deleted_at__isnull=True` | `tests/monitors/test_status_page.py`, `test_api.py` | ADR 0048; `pulse-data` |
| Cross-schema references have no foreign key | Writers of `monitors.contact_id` and `team_members.membership_id` call `require_active_member` / `active_member_with_email`; `api_keys.created_by_id` (nullable, may name an ended membership) is written only by `create_key` after the organization lock; `contact_problems()`, `team_member_problems()`, `api_key_creator_problems()` stay empty | Tests | ADR 0026; `pulse-tenancy` |
| A deferred foreign key fails at COMMIT, outside the service's `try` | `check_at_each_statement(<constraint>)` first in the transaction; never `SET CONSTRAINTS ALL` outside tests | Race tests, review | ADR 0026 amendment 2026-12-02; `pulse-data` |
| "Is the name free?" before inserting | Insert in a savepoint, map `violated_constraint(exc)` to a domain error; switch DRF's unique validators off | Tests | ADR 0003; `pulse-data` |
| Plain `select_for_update()` on a row other rows reference | `no_key=True` unless the lock must block deletes or key changes: plain FOR UPDATE also blocks every child INSERT's FK check | Race tests, review | ADRs 0030, 0034 |
| Sending mail from a request, inside a transaction, or with smtplib or `django.core.mail` directly | Only `core.mail.send`, from a task, outside any `atomic`, with the organization whose schema it runs in; headers and the recipient are checked there, and the outcome recorded | `RuntimeError` / `ValueError` from `send`; `tests/core/test_mail.py` | ADR 0045; `pulse-celery` |
| A new numeric setting with no bound | A bound in `core/system_checks.py` (next free `pulse.E0nn`) with its test; a line in `.env.example`, `.env.production.example` and README "Configuration" | Review | ADR 0032 |
| A secret stored in a column (a URL with a token, a signing secret, an MFA seed) | `core.encryption.seal` into a `*_ciphertext` binary column with its key id, the model declaring `ENCRYPTED`; reencrypt_secrets and check_secrets then cover it; never in `config`, a log line, an audit entry or an error | `tests/orgs/test_secret_commands.py` (a `*_ciphertext` column without `ENCRYPTED`) | ADR 0046 |
| A secret answered to its creator (a webhook's signing secret, an API key) | In the `201` only, with `Cache-Control: no-store`; every later read shows a fingerprint or a prefix; the test looks for the value in later answers, `caplog`, audit `changes` and a `400` | `tests/notifications/test_destinations.py`, `tests/apikeys/` | ADRs 0039, 0046 |
| A new required variable | Add it to `.env.example`, `.env.production.example`, both `collectstatic` lines of the `Dockerfile`, `config/settings_typecheck.py`, the `env:` of `ci.yml`, `base_env` in `tests/test_start_checks.py` and `loadtest/compose.compare.yaml`; a MINOR bump in 0.x | CI "Image builds", mypy, `test_start_checks.py`, `test_project_files.py` (the templates) | ADRs 0032, 0042 |
| A service added to `compose.yaml` outside the `demo` profile | It needs a memory limit in `compose.release.yaml` (`${PULSE_<SERVICE>_MEMORY:-<default>}`), a line in `.env.production.example`, and a row in docs/DEPLOY.md's table; Postgres alone has none | `tests/test_project_files.py` | ADR 0053 |
| Django 6 has `django.tasks` | Pulse queues with Celery through `orgs.worker.OrganizationTask`; don't mix | Review | ADR 0005 |
| A task queued from public runs in public | Queue from inside the organization; pass ids, load fresh | `tests/orgs/test_task_schemas.py` | ADR 0026; `pulse-celery` |
| pre-commit's mypy hook is `language: system` with `pass_filenames: false` | Commit with the project venv on PATH. It checks every file in `[tool.mypy] files`, staged or not: move untracked Python files in those folders aside before a partial commit | Commit fails | `.pre-commit-config.yaml` |
| The django-stubs plugin caches what it read from the settings | After changing `config/settings.py`, delete that checkout's `.mypy_cache` when mypy reports errors the code no longer has | Stale mypy errors | `pyproject.toml` |
| An app module imports a dev-only package | The runtime image has `requirements.txt` only | CI "Image works" | ADR 0019 |
| `pip-audit --disable-pip -r requirements-dev.txt` alone | With `--disable-pip` the nested `-r requirements.txt` is not followed: name both files | `tests/test_supply_chain.py` | ADR 0043 |
| Bumping ruff in one place | Its pin in `requirements-dev.txt` equals the ruff-pre-commit rev; Dependabot ignores ruff, so bump both by hand | `tests/test_project_files.py` | ADR 0043 |
| An action by tag, a base image without its digest | `owner/repo@<commit> # vX.Y.Z`; `name:tag@sha256:<index digest>` (`docker buildx imagetools inspect`) | `tests/test_supply_chain.py` | ADR 0043; DEBUGGING.md |
| A new shared model that points at a user or an organization | `backup/backup.py` restores it or lists it as left out | `tests/orgs/test_backup_shared_tables.py` | ADR 0029 |
| A new tenant route or method without its route tests | The list in `pulse-django`, "Add or change an endpoint", step 6 | `test_every_route.py`, `test_route_actions.py`, `tests/core/test_openapi.py` fail, naming it | ADR 0036; `pulse-django` |
| `transaction=True` tests | Use the `committed` fixture; the transactional cleanup empties the shared tables | Review | `pulse-testing` |
| A literal API key (`pulse_key_…`) in a file | Generate keys in tests (`create_api_key`, `keys.generate()`); only `apikeys/openapi.py`'s `EXAMPLE_KEY` is allowlisted (`.gitleaks.toml`) | gitleaks pre-commit hook, CI "Secrets (gitleaks)" | ADR 0039 |
| Literal schema names in tests (`org_17`) | `schema_of("acme")` or `acme.schema_name`: ids differ per database | Flaky under xdist | `tests/conftest.py` |
| `AddField` with `default=` only on a `NOT NULL` column | Django drops the database default, so the previous release's INSERT fails while it serves the new schema: `db_default` or `null=True` | `check-migrations.py` (CI `compat`), the release drill | ADR 0041; `pulse-data` |
| A drop or rename in one release | Expand, then contract across two releases, or `# contract:` with the reason; a planned stop when it cannot be split | `check-migrations.py --since`, the release drill | ADR 0041; `pulse-data` |
| Expecting a template ahead of the code to refuse signups | `ready`, with this code's release as its `newest_release` or `base_release`, is cloned with its migration records (`copy_migration_records`); behind, `migrating`, or newer migrations this code was not proven against (two releases ahead, two rollbacks) refuses | `tests/orgs/test_organizations.py`, `tests/orgs/test_schema_releases.py` | ADR 0026 amended 2026-12-10; `pulse-tenancy` |
| Renaming a column renames the API field | Keep the field's name with `source=`: the serializer is the contract | oasdiff in CI's `compat` job | ADR 0041; `pulse-django` |
| Deprecation headers on an error | `core.deprecation.deprecated` headers go on answers below 400 only: a non-member's 404 must stay an unknown slug's | `tests/core/test_deprecation.py` | ADR 0041 |
| Squashing tenant migrations | Don't: `check_template` ignores `replaces` and refuses every signup | Review | ADR 0026 |
| Changing a slug or public id; naming a schema from the slug | Both are immutable (`Organization.save` refuses); the schema is `org_<id>` | Tests | ADR 0033 |
| SQL identifiers built with f-strings | `psycopg.sql.Identifier` (`orgs.template._compose`); values as `%s` parameters | Review (`check-tenant-boundaries.py --changed <base> <sha>` lists every raw-SQL call site; `pulse-tenancy`) | SECURITY.md 6 |
| Comparing times written by two processes | Compare on the database clock (`core.db.database_clock()`, `clock_timestamp()`), not each process's `timezone.now()` | Review | ADR 0035 |
| A status chosen in a view or service | Services raise `core.errors`; `core/exception_handler.py` is the only mapping; no `try/except` in views | Review | ADR 0002; `pulse-django` |

## Python 3.14 under ruff and mypy strict

| Trap | Rule | Caught by | Source |
|---|---|---|---|
| `from __future__ import annotations`, quoted forward references | Annotations are deferred on 3.14: write them unquoted. Quote only what runs: a base class (`models.QuerySet["Organization"]`), `cast("T", x)`, a `TypeAlias` value | Quotes: ruff UP037 (backup/: review, py313). `from __future__`: review | Dockerfile, CI (3.14), `pyproject.toml` |
| `TypeVar` or `Generic[...]` in new code | PEP 695 is the house form: `def in_each_organization[T](...)`, `paginate_queryset[M: Model]` | ruff UP046, UP047 | `orgs/tenancy.py`, `core/pagination.py` |
| `type Role = ...` (UP040 proposes it) | Keep `TypeAlias` with `# noqa: UP040` where members are read: a `type` alias has no members, so `Membership.Role.OWNER` would raise. Never apply UP040's unsafe fix | Review (UP040 points at it) | `orgs/models.py` |
| `except A, B:` (PEP 758, 3.14) | The formatter writes it without parentheses when there is no `as`; with `as` they are required. backup/ stays 3.13 (`per-file-target-version`), so code moved into backup/ needs the parentheses. An editor that formats through stdin ignores `per-file-target-version` and writes the 3.14 form into backup/ | ruff format; in backup/, CI's `backup` job (backup's tests in its own 3.13 image) | `pyproject.toml`, ADR 0020 |
| `uuid.uuid7()` for an id a client sees | `uuid4` (public ids, sessions, lock tokens, request ids): uuid7 carries its creation time | ruff TID251 | `orgs/models.py`, `accounts/models.py` |
| Calling django-tenants or tenant-schemas-celery from app code | Both are untyped (`ignore_missing_imports`, so every call is `Any`): keep them behind `orgs/tenancy.py` and `orgs/worker.py` | Schema switches: ruff TID251 and `check-tenant-boundaries.py` in CI. Other calls: review | `pyproject.toml`; `pulse-tenancy` |
| A new top-level package | Add it to `[tool.mypy] files` (else the modules nothing imports are never type-checked) and `known-first-party`, and a `COPY <package>/ <package>/` line to the Dockerfile's runtime stage | `tests/test_project_files.py` | `pyproject.toml`, `Dockerfile` |

Add a line when a review finds a mistake that could repeat; drop one when a lint or test starts enforcing it (then
change "Caught by").
