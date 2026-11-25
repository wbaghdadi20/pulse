# 29. Backups: a daily pg_dump of the whole database, kept a week, restored by make targets

- Status: accepted
- Date: 2026-11-27 (Backups and a tried restore)

## Context

Postgres had no backup: a lost disk, a bad migration or a mistaken `DELETE` was
final. The purge worker that comes next hard-deletes whole organizations, and a
dump nobody ever restored is not known to work. Each organization is a schema
(ADR 0026), so one organization can be brought back alone from a dump of the whole
database.

## Options decided by the ticket

| How | Gives | Costs |
| --- | --- | --- |
| **`pg_dump --format=custom` on a schedule** | one consistent file made while Pulse runs; `pg_restore` can take any schema out of it | up to one interval of writes is lost |
| WAL archiving | minutes lost instead of up to a day | one more tool to run and watch (research note) |
| A replica | a second copy at once | copies a mistaken `DELETE` at once too |
| Copying the volume's files | nothing to install | not consistent while Postgres runs |

| What is dumped | Gives | Costs |
| --- | --- | --- |
| **The whole database, once** | one snapshot of the shared and tenant tables together; one organization comes out of it with `pg_restore --schema` | a dump grows with every organization |
| One dump per organization | small files | the shared rows and the schemas are no longer one snapshot |

Daily dumps, kept 7 days: up to a day can be lost. Hourly loses less and costs more
disk and load. Both are settings (`PULSE_BACKUP_INTERVAL_HOURS`,
`PULSE_BACKUP_KEEP_DAYS`).

## Options decided while building it

| The `backup` service | Gives | Costs |
| --- | --- | --- |
| **`backup/backup.py`, Python's standard library, in an image built from `postgres:16`** | `pg_dump` and `pg_restore` of the server's own major version; the schedule, the clean-up and the restores tested against a real Postgres in CI | Python and pytest on top of the Postgres image: 690 MB, 48 MB more than `postgres:16` |
| A shell script and cron | no Python | the clean-up and the restores' checks are hard to get right and to test in shell |
| `pg_dump` in the Pulse image | one image | every Pulse container could read the dumps' volume, and the Pulse image grows by a Postgres client of some other version |

| A full restore | Gives | Costs |
| --- | --- | --- |
| **Pulse's database renamed aside, the dump restored into `pulse_restoring`, renamed to `pulse` only when complete; `make restore-undo` swaps back, `make restore-done` drops the old one** | every step can be undone until the last; nothing is ever restored over data; a machine dying halfway leaves Pulse no database (it does not start) rather than a half-restored one | twice the disk until `make restore-done` |
| Restoring over the existing database (`pg_restore --clean`) | one database | no way back if the dump was the wrong one |

| Transactions of a restore | Gives | Costs |
| --- | --- | --- |
| **Into a new database: no single transaction; a failure drops that database** | locks are held per statement | none: an unfinished database never has Pulse's name |
| `pg_restore --single-transaction` everywhere | all or nothing | it holds a lock on every object it creates until the end: about 85 per organization, measured, so with Postgres's default lock table it fails near 70 organizations |
| **One organization into the running database: one explicit transaction** (`BEGIN`, its schema, its missing shared rows, `COMMIT` sent last), psql killed on any other path | all or nothing inside a database Pulse is using, even when pg_restore fails inside a table's data or the command is stopped halfway | about 85 locks, for one organization |
| `psql --single-transaction` | psql adds the `BEGIN` and `COMMIT` itself | psql commits at the end of its input: a stream cut inside a `COPY` ends that table's data early and the rest is committed, half a schema in a live database (a test reproduces it) |

| Naming the organization to restore | Gives | Costs |
| --- | --- | --- |
| **Its public id (`ORG_ID=`), read from the dump's `organizations` row; its id and schema `org_<id>` follow** | the one identifier that never changes and never passes to another organization, the one operators see in API answers, payloads and logs (ADR 0033) | a UUID to copy; `make restore-check` prints every organization in a dump with its slug and public id |
| Its slug | short to type | a slug can belong to another organization since the dump: the restore would bring back one organization under another's name |
| Its integer id or schema | what `pg_restore --schema` needs | not shown outside the database; easy to mistype into a neighbour's |

| Applying a restore into the running database | Gives | Costs |
| --- | --- | --- |
| **A plan first (dump and its time, the organization as the dump has it, destination, schema, shared rows, every conflict), applied only with `CONFIRM=yes`** | the operator sees what will change before anything does; every conflict at once, not one per try; the same command, so the plan and the change cannot drift | one more command to type |
| Apply at once | one step | a mistyped dump or public id is found after the fact |
| An interactive "type yes" prompt | one command | does not work through `docker compose run` without a terminal, or from a script |
| `CONFIRM=<digest of the plan>` | the change applied is exactly the plan read | a digest to copy; the dump and the public id already fix the plan, and the conflicts are read again inside the transaction |

The same rule covers the steps that drop data without bringing it back: `make
restore-undo`, `make restore-done` and `make restore-tenant-undo` print what they
would drop and act only with `CONFIRM=yes`. `CONFIRM` counts only on the command
line, never from the environment, where a forgotten `export` would turn every plan
into a change.

| Restoring one organization's shared rows | Gives | Costs |
| --- | --- | --- |
| **Only when its row in `organizations` is gone: the row with its public id, its memberships, and its members' accounts that are missing, with their ids. With the row there, none** | the running database decides who is a member: a member removed since stays removed; ids kept, so the schema's `assignee_id`s still point at the right memberships | when only the schema was lost, a membership added after the dump and deleted since does not come back, which is what we want |
| Every membership and account the dump has and the database lacks | nothing is left out | a member removed since gets access back |

The rows are read from a scratch database the dump's three shared tables are
restored into, and loaded with `COPY`, which carries every column type exactly;
the schema's SQL is streamed from `pg_restore` into the same `psql` session, never
held in memory. Conflicts refuse it, each named, and nothing is overwritten or
merged: the schema exists; a row has the organization's id or public id but is
another organization; another organization holds its slug; and, when the row comes
back, a member's email or account id (ids could be handed out again after a full
restore of an older dump) belongs to another account, or a membership id to another
membership. The plan reads them in a transaction it rolls back; the restore checks
them again inside its own transaction, under Pulse's clone lock, so a signup between
the two cannot be overwritten. Refused too: a dump whose shared tables have other
columns (another version of Pulse), or whose organization's schema is not
`org_<id>` (from before ADR 0033). The clone lock is taken only for the shared rows,
after the schema is loaded, so signups wait for that part only. When the row comes
back, the plan lists each membership with its email and role, and which accounts
come back with the dump's password, since those people get access again.

The undo's record is written before the transaction, with the rows it is about to
add, and completed after the commit: a restore killed after its commit can still be
undone, and one killed before leaves no schema, which the undo reports. The undo is
refused unless the schema is the very one the restore created (its oid, when the
record is complete) and the organization the same row (its id and public id), and
when someone joined the organization since.

| Ids after a restore | Gives | Costs |
| --- | --- | --- |
| **Every restored sequence moved 1,000,000 ahead (`ID_GAP`)** | ids handed out after the dump are not handed out again: alert receivers that drop a repeated `(organization_id, alert_id)` drop nothing new; a token of an account the restore took away names no new account; an integration holding monitor 3 never gets a different monitor 3 | ids jump. A heuristic, not a guarantee: if more than a million ids of one table were handed out between the dump and the restore, some repeat. The ids that leave Pulse (alerts, monitors, accounts) are far fewer; checks are many, but their ids never leave Pulse |
| Sequences as the dump had them | ids continue where the dump stopped | each of those cases, silently |
| The sequences of the database before the restore | exact | there is none after a lost disk |

Public ids come back from the dump as they were. No step of a restore makes one,
so receivers, logs and widgets go on naming the same organizations.

| State outside the database after a full restore | Gives | Costs |
| --- | --- | --- |
| **`make restore-clear-redis`: `api`, `worker` and `beat` stopped, then the databases of `CELERY_BROKER_URL` and `PULSE_REDIS_URL` (0 and 1 by default) emptied by a `flush_redis` command in a one-off `api` container, with Redis running; the stack left stopped for `make up`** | no task message, cached status page or check lock from after the dump reaches the restored data, whether or not Redis keeps its data, and whichever Redis and databases `.env` names | queued tasks from before the dump go too: an alert whose delivery was queued stays `pending`; a Django command for what `redis-cli` could do on the default setup |
| `redis-cli -n 0 FLUSHDB` and `-n 1` in the `redis` container | no new code | empties the wrong databases, or nothing that matters, when `.env` names others or another Redis |
| Leave Redis as it is | nothing to run | a check or an alert delivery queued after the dump runs against the restored rows; a cached status page from after the dump is served until it expires |
| Recreate the Redis container | nothing new to write | empties it only where Redis keeps no data; a production Redis that persists, or a managed one, keeps everything |

| Copies elsewhere | Gives | Costs |
| --- | --- | --- |
| **`make backup-export DIR=` copies the dumps a host folder lacks, `make backup-import FILE=` copies one back into the volume** | the runbook stays make targets only after a lost disk; whatever sends the folder elsewhere (rsync, an object store's client) is the operator's choice | the folder needs the same care as the database; Pulse does not send it anywhere itself |
| Pulse uploading to an object store | one step less | a provider, its credentials and their rotation inside Pulse |

Smaller choices, each with what it was chosen over:

| Choice | Instead of | Gives | Costs |
| --- | --- | --- | --- |
| A slot missed while the service was down is dumped when it starts | waiting for the next slot | a laptop asleep at 02:00 still gets its daily dump | one dump at an odd hour |
| A failed dump is tried again every 15 minutes until the next slot | waiting for the next slot | one failure does not cost a whole interval | a dump failing for a lasting reason logs an ERROR every 15 minutes |
| `pg_dump --lock-wait-timeout=300s` | waiting for ever | a dump stuck behind a migration fails with an ERROR, and is tried again | none measured |
| `make restore-check` drops its database when done, and the service drops a check's or a restore's scratch database a kill left when it starts | keeping it to look at | no full copy of every email and password hash left lying in the cluster | nothing to inspect afterwards |
| `make restore` and `make restore-undo` refuse while `api`, `worker` or `beat` runs | only counting connections | they connect per request and per task, so they are not always seen as connected | a `make down` first, which the runbook does anyway |
| A full restore names the memberships the dump gives back that were removed since | row counts only | the operator sees who has access again | one more query per restore |
| One organization's restore moves its schema's sequences `ID_GAP` ahead, as a full restore does | its sequences as dumped | alert ids handed out after the dump in that organization are not handed out again | ids jump |
| A file lock in the volume: one dump or restore at a time, the waiting one says so | refusing the second | a restore started at 02:00 waits for the dump instead of failing | a wait |
| A command stopped by SIGTERM (exit 143) or Ctrl+C runs its clean-up first | exiting at once | `make restore` never reports success on a half-restored database | a stop takes as long as the clean-up |

## Locks

A dump takes `ACCESS SHARE` on every table and sequence it reads and holds them to
its end. Measured on 2026-11-27 with three organizations' schemas (`org_2` to
`org_4`) and the dump held on its output: 222 relation locks, of which 12 per organization
(its 6 tables and their 6 identity sequences), 12 for the template schema, 16 for
`public`, and 158 on Postgres's own catalog. So a dump needs 12 x organizations +
186, about 200 more than the organizations' share.

Postgres has `max_locks_per_transaction` x `max_connections` lock slots for the
whole server, shared by every session: 64 x 100 = 6,400 by default, about 500
organizations. `postgres` runs with `max_locks_per_transaction=512`: 51,200 slots,
about 4,200 organizations at today's 12 locks each, or 2,100 when the tables per
organization double. Postgres sizes the lock table by every server process,
background workers included, so these counts err on the low side. It costs 20 MB of shared memory (143 MB to 163 MB, measured
with `postgres -C shared_memory_size`). Beat's tick reaches its budget near 750
organizations (ADR 0026), long before.

`ACCESS SHARE` blocks only `ACCESS EXCLUSIVE`: requests, checks, signups and the
roll-up go on during a dump (measured on 2026-11-27, with a dump held: a signup
took 0.24 s, the roll-up 0.84 s, and `make migrate` failed after 6.2 s naming
`org_3, globex (<public id>)`). A migration's `ALTER TABLE` or `LOCK TABLE` waits for the dump, and
everything on that table queues behind the migration. So:

- `migrate_all` sets `lock_timeout` to `MIGRATE_LOCK_TIMEOUT_MS` (5,000 ms) on every
  connection it uses: a migration that waits longer fails and names its schema, and
  is run again after the dump.
- The hourly roll-up runs each organization in one transaction with
  `ROLL_UP_LOCK_TIMEOUT_MS` (1,000 ms): a locked organization is logged and skipped,
  and the next run sums up the hours it missed.

## Consequences

- Up to one interval of writes is lost by a restore. Locally the dumps are on the
  same disk as the database; production copies them elsewhere (README).
- A dump holds every organization's data and every password hash. Only `backup`
  mounts the volume; the files are mode 0600 in a directory of mode 0700. The keys
  in `.env` are never in a dump, and are kept apart from them.
- A dump older than a deletion brings the deleted rows back.
- `run_check` and requests still wait without limit on a table a migration holds.
- Not done: the time of the last good dump as a metric ("Metrics" leaves it out);
  WAL archiving and replicas (a research note); exporting one organization for its
  customer.

## When to revisit

- **Losing up to a day is too much**: a customer or an incident asks for less
  than the interval can give. First lower `PULSE_BACKUP_INTERVAL_HOURS`; when a
  dump takes longer than a tenth of the interval, or minutes of loss are needed,
  move to WAL archiving with a tool built for it (the research note).
- **A dump takes longer than about 10 minutes, or the dumps outgrow their disk**:
  measured in the `dump ... written` lines (`duration_s`, `bytes`). Then dump per
  schema in parallel (`pg_dump --jobs` with the directory format), or move to WAL
  archiving and base backups.
- **The lock count nears the lock table**: `12 x organizations + 186` above about
  half of `max_locks_per_transaction x max_connections` (about 2,100 organizations
  today), or a dump failing with `out of shared memory`. Raise the setting, or dump
  in parts.
- **Tables per organization change**: the 12 locks per organization above, and
  the counts in the README and ARCHITECTURE, are measured again.
- **Someone needs rows back from a schema that still exists**, or one
  organization's data exported for its customer: neither is covered here; a
  restore into a scratch database and a copy of chosen rows would be the start.
- **A restored member must regain access**, or a membership deleted along with a
  schema must come back: today the running database's memberships stand whenever
  the organization's row exists; a step to re-add chosen memberships would be
  needed.
- **More than a million ids of one table can be handed out between two dumps**
  (watch the largest sequence's growth per interval): raise `ID_GAP`, or carry the
  sequences of the database before the restore over when there is one.
