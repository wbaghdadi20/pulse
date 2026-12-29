# Pulse review checklist

First walk the `pulse-gotchas` rows in `SKILL.md` and in the file of every area the diff touches. Then the sections
below for the paths it touches: they hold the checks nothing automatic makes, and point to the domain skill for the
rule itself. When the code and this list disagree, neither wins by itself (AGENTS.md, "Where the truth is"): the
disagreement goes in the review, with what was intended.

| The diff touches | Sections | Load |
|---|---|---|
| `*/views.py`, `*/serializers.py`, `*/urls.py`, `orgs/tenant_urls.py` | 1, 2, 9 | `pulse-django` |
| `*/services.py`, `orgs/members.py`, `orgs/invites.py` | 1, 2, 3, 4 | `pulse-django`, `pulse-data` |
| `orgs/policy.py`, `orgs/permissions.py`, `accounts/permissions.py` | 3 | `pulse-django`, then `pulse-security-review` |
| `*/models.py`, `*/migrations/*`, `*/preflight.py`, `migrate_all.py` | 4, 5 | `pulse-data`, `pulse-tenancy` |
| `orgs/tenancy.py`, `orgs/middleware.py`, `orgs/worker.py`, cache keys, a schema switch | 6 | `pulse-tenancy` |
| `*/tasks.py`, `monitors/locks.py`, `config/celery.py`, the beat schedule | 1, 4, 6 | `pulse-celery` |
| `tests/**` | 7 | `pulse-testing` |
| `*/openapi.py`, `docs/openapi.yaml`, `config/api_description.py` | 9 | `pulse-django` |
| `config/settings.py`, `config/env.py`, `core/system_checks.py`, `.env.example` | 10 | ADR 0032 |
| `docs/adr/*`, `ARCHITECTURE.md`, `README.md`, `SECURITY.md`, `docs/RESTORE.md` | 11 | the ADR it amends |
| Any Python file | 8, 12 | `pulse-gotchas/references/python.md` |
| A pattern in `scripts/sensitive-paths.txt` | all that apply; say a security review is due | `pulse-security-review` |

## 0. The contract

- Every acceptance criterion is met: name the file and the test for each.
- Nothing outside the scope: no drive-by refactor, new dependency or setting nobody asked for. Each extra is a
  finding, with the line.
- What the PR leaves out is in its "Not done here", and matches the contract.

## 1. Layering (ADR 0002)

- Views parse, call **one** service and shape the answer: no `Model.objects`, `select_for_update`,
  `transaction.atomic` or rule in a view.
- Serializers never write and have no `create()` or `update()` that would bypass the service.
- Services import nothing from `rest_framework` or `django.http` and know no status codes.
- Tasks call the **same** service as the view; a second copy of a rule in a task is a defect waiting to happen.
- `monitors/incidents.py` (`decide`, `opening`, `rule_for`) and `monitors/verdict.judge` stay pure: no I/O, ORM or clock.
- New code reuses what exists: `orgs.members` for people, `teams.services.given_team` for a team named in a body or
  query, `monitors.services._monitors(caller)` for every monitor read, `core.pagination` for lists.

## 2. Errors and statuses (`pulse-django` errors-and-statuses.md)

- A new error subclasses the right base, in the app's `errors.py`; its status follows the "Which error" table.
- A lock wait that gives up answers 503 with `Retry-After`, never a 500.
- A 404 body is the same for a real and a made-up id.
- A new endpoint states its order of answers, and a test holds it.

## 3. Roles and object-level access (ADRs 0035, 0036)

- Each write service calls `policy.require` **itself**, with the action the service chooses; the view only passes
  the caller.
- A new `Action` goes through all five steps (`pulse-django` policy-and-visibility.md, "Adding an action"), including
  whether a key may do it.
- An `Actor` of a person is built with the session's `factor` (`current_factor(request)`, or the caller's kept across a
  re-read); a change that skips `policy.require` (one's own place) calls `require_own_change`. Nothing outside
  `orgs.policy` reads `factor`.
- People changes check again under the organization's row lock (`members.require_again(caller, action, factor)`, or for an actor that
  may be a key `lock_this_organization()` + `again(actor)` + `policy.require`, logging `key_ids_of(actor)`); monitor changes re-read
  the team, name and `is_public` under the row lock, so the state judged is the committed one.
- New routes go into `test_every_route.py`'s cases, not into an exception list.

## 4. Transactions, locks, constraints (`pulse-data`)

- A service that reads, checks and writes opens its own `transaction.atomic()`. A view that writes although it answers
  an error keeps `transaction.non_atomic_requests` (`accounts/views.py`).
- Locks in the order and strength `pulse-data` gives; a new path that locks in another order is a deadlock waiting
  for load.
- One check per interval stays a Postgres claim plus an owner-checked Redis lock.

## 5. Migrations (`pulse-data` migrations.md)

- Run `python3 .claude/skills/pulse-data/scripts/check-migrations.py`; judge each "check" line it prints.
- Data a migration writes is also right in the template.
- `migrate_all` gives up after 5 s on a lock: no table rewrite of `checks`, no long `ALTER` on a hot table.
- A migration works with the previous release (ADR 0041): expand now, contract a release later with `# contract:`;
  `db_default`, not `default=`; or it is registered in `PLANNED_STOPS` and the upgrade notes (`docs/upgrade/`) say
  so. A task's name and arguments stay accepted for one release.
- A refusal's preflight names the organization by slug and the monitor by id, never by URL.
- A rollback is the previous release's image (docs/DEPLOY.md "Rolling back", ADR 0041): the migration must leave it working;
  `make migrate-orgs-back` is for development only and refuses with `PULSE_VERSION` set: never a release's way back.

## 6. Tenancy (`pulse-tenancy`)

- Run `python3 .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py`, then the same script with
  `--changed <base> <sha>`, and read each raw-SQL call site it lists (`pulse-tenancy`, "Before review").
- Every service that stores a membership id checks it.
- A new cache use says which cache it needs (schema-prefixed `default`, or `ratelimit`).
- Logs name an organization by public id and slug, never by email, integer id or schema name.

## 7. Tests (`pulse-testing`)

- At the lowest useful layer: services without HTTP, views through a client.
- A race is proven on two connections with committed rows (`tests/orgs/test_invite_race.py`,
  `tests/accounts/test_refresh_race.py`). A single-connection test of a race proves nothing: say so.
- Each test would fail if the line it guards were removed: check one or two by reading.
- No real DNS, HTTP or Redis outside `dns`, `fake_check` and `redis_db`.

## 8. Performance

- Growing lists use keyset pages (ADR 0011); a monitor's latest check comes from the same query (ADR 0012); uptime
  reads the covering index (ADR 0022); long windows read hourly rows (ADR 0024).
- Batch work deletes and updates in one statement, inside the per-organization loop.

## 9. API surface (ADR 0028)

- Every view method has its `extend_schema` (summary, description, example, errors, operation id), and
  `docs/openapi.yaml` is regenerated and committed.
- Within a version line the API only adds; a break is marked and the upgrade notes say what a client does. From 1.0.0 on,
  what is removed or renamed was deprecated first (`core.deprecation`, at least 90 days and one release, ADR 0041); an operation refused to keys is in
  `REFUSED_TO_KEYS` in `tests/core/test_openapi.py`.

## 10. Settings (ADR 0032)

- Read through `config/env.py`'s typed readers, bounded in `core/system_checks.py`, listed in `.env.example`.

## 11. Documentation

- A decision has an ADR (options, what each gives and costs, the choice, "When to revisit") or amends the one it
  changes. Known limits are added where the PR leaves one.
- Changed behaviour is stated in its authority (AGENTS.md, "Where the truth is"), and no other copy contradicts it:
  search for the old wording yourself. Where a document and the code disagreed, the PR shows which was intended.
- A new or changed way in, secret, outbound request, image or accepted risk is in SECURITY.md: no search finds what
  is missing.
- In a docs-only PR, each claim matches the code at the SHA: a route, a status, a limit, a file name.

## 12. Code

- Comments only where the code cannot say it, or for a real quirk. Flag narration, restated names, and "why" that
  belongs in the commit, the ADR or the test name: list them in "Comments the change makes unnecessary".
- Names say what a thing is. No dead or commented-out code, no TODO without a ticket.
- No real people's names, private paths or ticket ids in code, docs, branch names or commit subjects; conventional
  subjects (`feat(monitors): ...`).
