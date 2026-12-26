# Migrations across schemas

## How they run

`make migrate` runs `manage.py migrate_all` in the `api` container (in a second checkout, run that command on the
host: `pulse-testing` running.md). In order: refuse a database from before organizations; refuse one where any schema's `newest_release` (the
oldest of them, so a run that stopped partway counts) is older than `orgs.releases.PREVIOUS_RELEASE`, naming the release to install first (releases are installed in turn, ADR 0041
Decision 10; `PREVIOUS_RELEASE` is set with each version bump, and the compat job checks it); set a 5 s `lock_timeout` on
every connection; preflight (each `Check` in `PREFLIGHT_CHECKS` in every organization where its migration is not
applied yet: any refusal stops everything before a schema moves); planned stops (each `PlannedStop` in
`PLANNED_STOPS` not applied yet where its app has tables: the preflight alone fails naming them, and `migrate_all`
refuses while another client is connected); public (`--shared`); then `MIGRATE_ALL_LOCK` on a connection of its own (not
before: `orgs.0006` refuses any other connection), so a second run at the same time stops before the template, and the run checks it still holds it (`RunLock.still_held`) before each `ready` and at its end; the template, under its advisory lock; then every
organization, deleted ones included, oldest first, one `migrate_schemas --schema` call each (`migrate_organization`): a
deleted one whose grace period is over and whose schema is gone (purged) is skipped with a WARNING
`schema_missing_not_migrated`; an active one, or a deleted one still within its grace period, whose schema is gone
stops the run before anything runs in it (ADR 0061). The release check uses the same rule
(`releases.purged_organizations()`): `make releases` names a purged organization and does not fail on it. Each schema's row in `public.schema_releases` (`orgs/releases.py`) is set `migrating`
before it moves and `ready` at this release after (`newest_release`, a high-water mark, only moves up); it stops at the first schema that fails, naming it, logging
`schema not migrated` at ERROR and leaving that row `migrating` (so a failed template refuses signups); a rerun
applies what is left. `make releases` lists the rows and fails on any not `ready` here. `make preflight` runs only the
preflight: run it with the new image before starting it. A release runs `migrate_all` with the new image while the
previous release still serves, then replaces the code (ADR 0041).

## Writing one

**The previous release runs on it** (ADR 0041). Between `migrate_all` and the new code starting, and after a
rollback, the previous release's api, worker, deliveries, scheduler and beat use the new schema:

- **Add** tables, nullable columns, columns with a constant `db_default` (Postgres adds those without a rewrite;
  Django drops a plain `default=` from the database, so the old code's INSERT fails on `NOT NULL`), indexes, and
  constraints the previous release's validation already enforces.
- **Remove or rename in two releases.** Release N stops reading the column and removes it from the model state
  only: `migrations.SeparateDatabaseAndState(state_operations=[migrations.RemoveField(...)])`, with no database
  operation, after an `AlterField` to `null=True` or a `db_default` if it is `NOT NULL` (the code no longer writes
  it). Release N+1 drops it: `migrations.RunSQL("ALTER TABLE ... DROP COLUMN ...", RunSQL.noop)  # contract: unread
  since 0.4.0`. A rename is add, copy, then drop the old one. The second half is merged only after the first is
  released: CI compares with the last release.
- **Mark** each contracting operation (`RemoveField`, `DeleteModel`, `RenameField`, `RenameModel`,
  `AlterModelTable`, `RemoveConstraint` of a `uq_` constraint, an `AddField` without `null=True` or `db_default`)
  with `# contract: <why the previous release no longer needs it>` on its line or the line above.
  `check-migrations.py` fails an unmarked one; `AlterField`, `AddConstraint`, `RunSQL` and `RunPython` get a
  reminder to ask the same question.
- **A planned stop** when it cannot be split (a volatile default, a type change, a repair under `LOCK TABLE` on a
  large table): `PlannedStop(("<app>", "<migration>"), "<why>")` in `PLANNED_STOPS` in `migrate_all.py`, and the
  upgrade notes say so, in the same PR, under "Database and migration" (`docs/upgrade/from-v<last release>.md`,
  from `.github/release-notes-template.md`). docs/DEPLOY.md, "A planned stop", is the runbook.
- **Tasks too**: a Celery task's name and arguments stay accepted for one release (`pulse-celery`).

- Tenant apps (`monitors`, `teams`, `apikeys`, `audit`, `notifications`) migrate the template and every `org_<id>`;
  shared apps (`core`, `accounts`, `orgs`) public only. A `RunPython` in a tenant app runs once per schema;
  `schema_editor.connection.schema_name` names it in messages. Data it writes must also be right in the template,
  which every new organization is cloned from.
- ruff and mypy skip `*/migrations/*`: everything else in a migration is review-only. `check-migrations.py` covers
  the mechanical part, and `check-migrations.py --all` runs in CI. A schema switch made by a Python call in a
  migration fails `check-tenant-boundaries.py` (CI too). One made in SQL (`migrations.RunSQL` with `SET search_path`,
  or `set_config('search_path', ...)`) fails no CI step: review.
- Historical models only (`apps.get_model("monitors", "Monitor")`). Copy a helper into the migration as it was when it
  ran (`monitors/migrations/0017_no_credentials_in_urls.py`).
- Every `RunPython`/`RunSQL` has a reverse, real code or `.noop`. Say what the reverse leaves behind.
- **Repairing rows before a constraint**: `RunSQL("LOCK TABLE monitors IN ACCESS EXCLUSIVE MODE", RunSQL.noop)` first
  (no row written between the repair and the constraint, no deadlock with a check storing its result), then the
  `RunPython`, printing one line per changed row with its schema, then `AddConstraint` (`0013`, `0015`).
- **A migration that refuses** (raises when rows break a new rule) also gets a preflight `Check` in the app's
  `preflight.py`, added to `PREFLIGHT_CHECKS` in `migrate_all.py`, reading the columns in plain SQL as they are before
  the migration (`monitors/preflight.py`). It names organizations by slug and monitors by id, never by URL.
- **Indexes on `checks` and `check_hours`**: `atomic = False` and `core.migration_operations.AddIndexConcurrently` /
  `RemoveIndexConcurrently` (they rebuild an invalid index left by a stopped run and fall back to plain operations
  inside a test's transaction). New index first, then drop the old (`0019`).
- **`atomic = False`: each statement is its own commit**, so a run can stop between any two and must finish when run
  again. Never `AlterField`, `RenameField` or `RenameModel` there: Django drops the foreign key and adds it again, and a
  rerun after a stop between the two leaves it out while `migrate_all` succeeds. `check-migrations.py` refuses it, and
  `schema_editor.alter_field`. It cannot see SQL that a `RunPython` runs or that is put together from parts, a
  `schema_editor.remove_constraint` followed by `add_constraint`, nor code a migration imports: review those by hand.
  To drop only a foreign key's index: `core.migration_operations.RemoveForeignKeyIndexConcurrently`. Add the migration
  to `tests/orgs/test_stopped_migrations.py`, which stops it after every statement.
- **Customer data**: a change that refuses or rewrites it ships in two releases (ADR 0003 amendment 2026-11-24): the
  validator and an announcement first; then fix what is left, `AddConstraint` as `NOT VALID`, then `VALIDATE
  CONSTRAINT`.
- A long rewrite holds locks per organization: measure it per million rows and record the numbers (ARCHITECTURE.md
  "Known limits" has `0018`'s).
- Never squash tenant migrations; never edit an applied one.

## Testing one

Copy `tests/monitors/test_outcome_migration.py`:

```python
pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]
BEFORE = ("monitors", "0017_no_credentials_in_urls")
# back
call_command("migrate_schemas", *BEFORE, schema_name=org.schema_name, verbosity=0)
# the old models
old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
# write rows with old.get_model(...), then, in tests only (deferred FKs block ALTER
# until they are checked):
cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
# forward
call_command("migrate_all", "--no-input", verbosity=0)
```

- Two organizations and the template; forward, back, forward again.
- A refusal: the preflight names every organization and monitor, and no schema moved.
- `atomic = False`: assert the operation runs outside a transaction (`test_the_swap_runs_outside_a_transaction`).
- Then run the suite once with `--create-db`.

## Going back

A rollback is the previous release's image (docs/DEPLOY.md, "Rolling back"): its `migrate_all` applies nothing,
since the newer migrations work with its code. The window is one release (N-1): rolling back past one release, or
skipping a release on the way up, is not supported. Unapplying migrations by hand is only for a planned stop: write its
steps in the upgrade notes (`migrate_schemas <app> <name> --schema=tenant_template`, then `migrate_schemas <app>
<name>`, template first). `make migrate-orgs-back TO=<n>` undoes `orgs` migrations with every process stopped, in development only (it refuses with `PULSE_VERSION` set).
After a rollback, `make releases` shows the previous release for every schema, with `newest <the newer one>`; the
rolled-back tag goes in `.github/withdrawn_releases.txt` so CI compares the next release with the one that runs.
