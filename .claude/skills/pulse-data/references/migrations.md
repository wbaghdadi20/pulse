# Migrations across schemas

## How they run

`make migrate` runs `manage.py migrate_all` in the `api` container (in a second checkout, run that command on the
host: `pulse-testing` running.md). In order: refuse a database from before organizations; set a 5 s `lock_timeout` on
every connection; preflight (each `Check` in `PREFLIGHT_CHECKS` in every organization where its migration is not
applied yet: any refusal stops everything before a schema moves); public (`--shared`); the template, under its
advisory lock; then every organization, oldest first. It stops at the first schema that fails, naming it.
`make preflight` runs only the preflight: run it with the new image before starting it.

## Writing one

- Tenant apps (`monitors`, `teams`) migrate the template and every `org_<id>`; shared apps (`accounts`, `orgs`) public
  only. A `RunPython` in a tenant app runs once per schema; `schema_editor.connection.schema_name` names it in
  messages. Data it writes must also be right in the template, which every new organization is cloned from.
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

README "Releases" lists, per version, the `migrate_schemas <app> <name> --schema=tenant_template` and then
`migrate_schemas <app> <name>` commands, template first (in the other order an organization that signs up in between
keeps the newer schema). A migration that cannot simply be unapplied adds its steps there. `make migrate-orgs-back
TO=<n>` undoes `orgs` migrations with every process stopped.
