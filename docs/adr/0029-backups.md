# 29. Backups: a daily pg_dump of the whole database, kept a week, restored by make targets

- Status: accepted
- Date: 2026-11-25 (Backups and a tried restore)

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
| **One organization into the running database: one transaction** (`psql --single-transaction`): its schema, then its missing shared rows | all or nothing inside a database Pulse is using | about 85 locks, for one organization |

| Restoring one organization's shared rows | Gives | Costs |
| --- | --- | --- |
| **Only when its row in `organizations` is gone: the row, its memberships, and its members' accounts that are missing, with their ids. With the row there, none** | the running database decides who is a member: a member removed since stays removed; ids kept, so the schema's `assignee_id`s still point at the right memberships | when only the schema was lost, a membership added after the dump and deleted since does not come back, which is what we want |
| Every membership and account the dump has and the database lacks | nothing is left out | a member removed since gets access back |

The rows are read from a scratch database the dump's three shared tables are
restored into, and loaded with `COPY`, which carries every column type exactly;
the schema's SQL is streamed from `pg_restore` into the same `psql` session, never
held in memory. Refused when a member's email, or a member's account id (ids are
handed out again after a full restore of an older dump), belongs to someone else
now, or when the dump's shared tables have other columns than the running ones
(another version of Pulse). Pulse's clone lock is taken only for the shared rows,
after the schema is loaded, so signups wait for that part only. The undo is
refused unless the schema is the very one the restore created (its oid) and the
organization the same row.

| Ids after a restore | Gives | Costs |
| --- | --- | --- |
| **Every restored sequence moved 1,000,000 ahead (`ID_GAP`)** | an id handed out after the dump is never handed out again: alert receivers that drop a repeated `(organization, alert_id)` drop nothing new; a token of an account the restore took away names no new account; an integration holding monitor 3 never gets a different monitor 3 | ids jump; one interval would have to hand out a million ids of one table for two to meet, and the ids that matter (alerts, monitors, accounts) are far fewer |
| Sequences as the dump had them | ids continue where the dump stopped | each of those cases, silently |
| The sequences of the database before the restore | exact | there is none after a lost disk |

| Copies elsewhere | Gives | Costs |
| --- | --- | --- |
| **`make backup-export DIR=` copies the dumps a host folder lacks, `make backup-import FILE=` copies one back into the volume** | the runbook stays make targets only after a lost disk; whatever sends the folder elsewhere (rsync, an object store's client) is the operator's choice | the folder needs the same care as the database; Pulse does not send it anywhere itself |
| Pulse uploading to an object store | one step less | a provider, its credentials and their rotation inside Pulse |

Other choices: a missed slot (the service was not running at 02:00) is made up when
the service starts; `pg_dump` gives up after 5 minutes on any of the table locks
it takes at its start (`--lock-wait-timeout`), so a dump stuck behind a migration
fails with an ERROR instead of hanging, and a failed dump is tried again every 15
minutes until the next slot, so one failure does not cost a whole interval; `make restore-check` drops its database when done;
an organization's restore records the rows it added, so that
`make restore-tenant-undo` deletes those and nothing else; two restores never
run at once (a file lock in the volume); a command stopped by SIGTERM (exit 143)
or Ctrl+C runs its clean-up first, so `make restore` never reports success on a
half-restored database.

## Locks

A dump takes `ACCESS SHARE` on every table and sequence it reads and holds them to
its end. Measured on 2026-11-25 with two organizations: 213 relation locks, of which
12 per organization (its 6 tables and their 6 identity sequences), 12 for the
template schema, 16 for `public`, and 161 on Postgres's own catalog. So a dump
needs 12 x organizations + 189, about 200 more than the organizations' share.

Postgres has `max_locks_per_transaction` x `max_connections` lock slots for the
whole server, shared by every session: 64 x 100 = 6,400 by default, about 500
organizations. `postgres` runs with `max_locks_per_transaction=512`: 51,200 slots,
about 4,200 organizations at today's 12 locks each, or 2,000 when the tables per
organization double. It costs 20 MB of shared memory (143 MB to 163 MB, measured
with `postgres -C shared_memory_size`). Beat's tick reaches its budget near 750
organizations (ADR 0026), long before.

`ACCESS SHARE` blocks only `ACCESS EXCLUSIVE`: requests, checks, signups and the
roll-up go on during a dump (measured: a signup took 0.23 s with a dump halted
halfway). A migration's `ALTER TABLE` or `LOCK TABLE` waits for the dump, and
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
