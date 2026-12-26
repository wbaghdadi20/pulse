# Running the tests

## In the checkout the dev stack runs from

```bash
make test                                              # pytest -q -n auto in the api container
make test ARGS="tests/teams -k race"                   # a folder, a name filter
docker compose exec api pytest --create-db -n auto     # after adding or changing a migration
docker compose run --rm catcher pytest -q              # the catcher's own tests
docker compose run --rm backup python3 -m pytest -q    # the backup service's, against the postgres service
```

The backup tests' off-site part copies to restic's local backend in the test's folder; the rest-server and SSH
server tests skip unless `BACKUP_TEST_REST_URL`, or `BACKUP_TEST_SFTP_URL` with `BACKUP_TEST_SFTP_KEY` and
`BACKUP_TEST_SFTP_KNOWN_HOSTS`, are set. CI's `backup` job starts both servers and sets `BACKUP_TEST_*_REQUIRED=1`,
which turns a missing address into a failure. From a worktree, run the image with `docker run` on a network of your
own with a `postgres:16`, a `restic/rest-server` (`OPTIONS=--append-only`, `DISABLE_AUTHENTICATION=1`) and an
`atmoz/sftp` container, the digests as in `ci.yml`.

## From a second checkout (a git worktree, another clone)

`compose.yaml` has `name: pulse` and `compose.override.yaml` mounts the directory `make up` ran from, so from here
`make test` tests the stack's checkout, `make openapi` rewrites its `docs/openapi.yaml`, and `make down` stops the
stack for everyone. Run on the host instead, the way CI does:

1. Start a Postgres 16 (with `-c max_locks_per_transaction=512`, as `compose.yaml` does) and a Redis 7 of your own,
   under a compose project name other than `pulse` (`docker compose -p <name>`) and on host ports nothing else uses
   (`127.0.0.1::5432` lets Docker pick one). Never the `pulse` project's containers or volumes.
2. Export what the `env:` block of `.github/workflows/ci.yml` sets, pointing at them: `POSTGRES_HOST`,
   `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `CELERY_BROKER_URL` (Redis db 0), `PULSE_REDIS_URL` (db 1), and
   throwaway `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `PULSE_JWT_SECRET`. Add two it does not set: `POSTGRES_PORT`
   (yours) and `PULSE_SECRETS_KEY` (a generated Fernet key: the "Secrets key" step has the command).
3. From the checkout's top, with the project's virtualenv on `PATH`, run AGENTS.md "Definition of done" as written:
   `pytest -n auto`, `python manage.py makemigrations --check --dry-run`, the `spectacular` command and its `diff`.
4. When done, remove the containers and their data (`docker compose -p <name> down -v`).

Two runs at once against the same Postgres and `POSTGRES_DB` share the `test_<db>_gwN` databases: run one at a time.

Report the real numbers (passed, failed, skipped, time) in the PR's "How it was tested".

## Reading failures

| Symptom | Usual cause |
|---|---|
| `relation "..." does not exist`, or a column missing after a migration change | The kept test database: `--create-db` |
| Passes alone, fails with `-n auto` | A literal schema name, a Redis key without `redis_db`, or a `committed` test that left rows |
| `committed` fails with rows in public | The test created users, memberships, organizations or operator events (a signup, a recovery proof) and did not delete them |
| `assert_in_acme` fails | A default fixture (`user`, `monitor`) used outside acme: name your own member |
| A 404 where a 403 was expected | The caller is not a member of that organization, or the role check runs before the lookup |
| `TemplateNotReady` in a test that migrates | The template was left behind, or a test left its `schema_releases` row `migrating` or at another release: migrate with `migrate_all`, or `--create-db` |
| Hypothesis `Flaky` or a deadline in CI only | Reproduce from the `print_blob` output; CI has no example database |
| CI fails, local passes | An environment variable or a host name (docs/DEVELOPMENT.md "Continuous integration") |
| `compat` fails, `ci` passes | The change breaks the last release: its API (oasdiff, a removal before its sunset), a migration the previous release cannot run on (`check-migrations.py --since <tag>`, `pulse-data`), or the release drill (README "Continuous integration", the `compat` table) |

Coverage (`pytest --cov`) and mutation testing (`mutmut`): docs/DEVELOPMENT.md "Tests" and "Mutation testing".
