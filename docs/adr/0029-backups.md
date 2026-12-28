# 29. Backups: a daily pg_dump of the whole database, kept a week, restored by make targets

- Status: accepted, amended 2026-12-01 (after review), 2026-12-02 (sessions), 2026-12-02 (teams: the locks of a dump), 2026-12-03 (invites), 2026-12-17 and 2026-12-26 (the locks of a dump, measured again) and 2026-12-26 (people who left)
- Date: 2026-11-27 (Backups and a tried restore)

## Context

Postgres had no backup: a lost disk, a bad migration or a mistaken `DELETE` was
final. The purge worker that comes next hard-deletes whole organizations, and a
dump nobody ever restored is not known to work. Each organization is a schema
(ADR 0026), so one organization can be brought back alone from a dump of the whole
database.

## Options settled before this record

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
| **Only when its row in `organizations` is gone: the row with its public id, its memberships, and its members' accounts that are missing, with their ids. With the row there, none** | the running database decides who is a member: a member removed since stays removed; ids kept, so the schema's `contact_id`s (the `assignee_id`s before teams) and `team_members.membership_id`s still point at the right memberships | when only the schema was lost, a membership added after the dump and deleted since does not come back, which is what we want |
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

## Amended 2026-12-01: after review

**Which dumps are removed.** `PULSE_BACKUP_KEEP_DAYS=N` removed every dump older
than N days, counted from the end of the newest dump. The dump before it is one
interval older plus the dump's own time, so with `1` and daily dumps only the
newest stayed: a mistaken change before 02:00 was dumped, and the last clean dump
removed, by the same run.

| Rule | Gives | Costs |
| --- | --- | --- |
| **Keep the newest dump at least N days older than the latest one, and every dump after it** | a dump at least N days old is always there, whatever the interval and however long a dump takes; `1` with daily dumps keeps two | with daily dumps, N + 1 of them (8 by default), and one more on a day a dump starts a second later than the one N days before |
| Refuse to start when `N x 24 <= PULSE_BACKUP_INTERVAL_HOURS` | no new rule | the setting still means fewer dumps than its name says; `7` keeps 7 dumps, the oldest 6 days old |
| Always keep the dump before the newest | the case reported | `N` still counts dumps, not days |

**A dump that hangs.** `pg_dump --lock-wait-timeout` bounds waiting for a lock,
not a connection that stops answering; nothing else bounded it, and the dump held
the volume's lock, so every restore waited for ever too. `DUMP_TIMEOUT_S`, 3 hours,
ends it as a failed dump: logged, tried again in 15 minutes. Chosen over a fraction
of the interval: a dump an hour long already calls for the changes below (_When
to revisit_), and the schedule never starts two at once.

**Removing an old dump fails.** It was counted as a failed dump, so the service
made another full dump 15 minutes later. Now each dump that cannot be removed is
logged at ERROR, and the new dump counts as made.

**Being told.** The `backup` container is now `restart: unless-stopped` (a start
refused by a setting shows as restarting, not exited) and has a health check,
`python3 backup.py health`, every 10 s, unhealthy after 18 failing checks in a row
(3 minutes). Unhealthy means one of two things:

- **A dump failed**, and none has succeeded since. A failed dump leaves `.failing`
  in the volume with the time of its failure, written whole like the undo's
  records; a good one removes it. A failed one-off `make backup` counts too. When
  the service starts with one, it removes it and tries again at once, so it is
  healthy while that dump runs and `up --wait` does not fail on a failure from
  before; a failure marks it again, with the new time.
- **The schedule stopped without failing**: no dump for two intervals while the
  service ran (`.serving` holds when it started). The service waiting for ever
  on the volume's lock, behind a restore that hangs, is one way: the restores
  have no timeout.

| Health means | Gives | Costs |
| --- | --- | --- |
| **A dump failed, or none for two intervals since the newest dump or the service's start, whichever is later** | a failure seen 3 minutes later; a stuck schedule seen after two intervals; a service started after a long stop is healthy while it catches up | two small files in the volume; a dump that cannot write `.failing` is seen only as a stuck schedule (the partial file is removed first, so a full disk has room for it) |
| Only a dump failed | one file | a schedule stuck without failing stays healthy for ever |
| Only the newest dump's age | no file | a service started after a long stop is unhealthy until its first dump ends, and `up --wait` fails when that is slow; a failure is seen only an interval later |

No `start_interval`: Docker's documentation says it needs Engine 25 or later,
which nothing else here does. A check every 10 s holds `up --wait` at most 10 s. Still not done: anything outside Docker that watches the health and tells
someone.

**`postgres:16` stops with SIGINT.** The image inherited `STOPSIGNAL SIGINT`, so
`docker stop` raised `KeyboardInterrupt` in `backup.py` instead of its SIGTERM
handler: a traceback and exit 130 on every stop. The image sets `STOPSIGNAL
SIGTERM`.

**The make targets on a release.** They ran `docker compose`, which adds
`compose.override.yaml`: on the production host a restore's `make up` built the
development image from the checkout and started `shop`, and after a bad
migration applied it again.

| How the targets reach production | Gives | Costs |
| --- | --- | --- |
| **`PULSE_VERSION` exported, as running a release already needs, or in `.env`: the targets a restore uses then run `-f compose.yaml -f compose.release.yaml` and leave `shop` alone** | the same runbook and targets on both; going back to the release before a bad migration is setting that variable; every target prints the files it uses; in `.env`, a new shell or `sudo` sees it too | a production host with it in neither runs the development stack: the runbook says to set it in `.env` and to check the `docker compose` lines |
| `STACK=release` on every command | explicit | one forgotten on one step does the same harm |
| A production section with the Compose commands | no Makefile change | two runbooks to keep in step |

On a release host `api`, `worker` and `beat` come from the tag, while `backup`,
`backup.py` and the Makefile come from the checkout. So the checkout is the tag
`PULSE_VERSION` names, or newer: `backup.py` names the shared tables the release's
migrations made, and `tests/orgs/test_backup_shared_tables.py` checks that only
at the same commit.

| Where a release host's `backup` comes from | Gives | Costs |
| --- | --- | --- |
| **Built from the checkout (`--build`)** | no change to the release workflow; a fix to `backup.py` reaches the host with the checkout | the checkout has to match the release |
| Published with the release, as a second image | one version for everything on the host | the release workflow builds, tests and pushes a second image, and `compose.release.yaml` names it |

`--build` stays in both: `compose.release.yaml` removes the `build:` of `api`,
`worker` and `beat`, so it builds only `backup`, `catcher` and `flaky` from the
checkout. Without it a release host kept the first `backup` image it built, and
fixes to `backup.py` never reached it.

> Replaced on 2026-12-14 by [ADR 0053](0053-deployment-artefact.md): the second option, a published
> `pulse-backup`.

The values given on the command line (`FILE`, `ORG_ID`, `DIR`, `CONFIRM`) were
put inside `'...'` or `"..."`, so a quote in one ran as shell.

| Passing them to the shell | Gives | Costs |
| --- | --- | --- |
| **Each quoted whole by make, any `'` in it escaped** | the printed command shows the value, ready to type again | make still expands a `$` in a value before quoting it; a path with a space is refused, since `$(abspath)` and `$(dir)` split it |
| Through the environment (`"$$FILE"`) | the shell never parses the value | the printed command shows `$FILE`, not what runs |
| Refusing any character outside a dump name, a UUID or a plain path | no quoting | a legitimate path with an odd character is refused |

**After a full restore's last rename** it is done: it says so first, and the
record of the dump, the row counts and the access given back are reported, and
their failure no longer makes `make restore` report one. A restore after a lost
disk keeps no record: there is no database before it to go back to.

**A name with an impossible time** (`pulse-20261131T020000Z.dump`) is not a dump:
listing the dumps no longer fails on it, and `make backup-import` refuses it.

**Counting rows** for `make restore-check` and `make restore` was one `UNION ALL`
over every table: one statement holding a lock on every table and index at once.
Measured on 2026-12-01 on Postgres 16 with its default lock table (64 x 100) and
400 schemas of 6 tables and 3 indexes each: it failed with `out of shared memory`,
while `pg_dump` of the same database succeeded. Now one statement per table: all
2,400 counted in 0.6 s.

**Undoing a restore that may not have committed.** The undo's record is written
before the transaction; while it says pending, the undo did not check that the
schema was the one the restore made, so after a failed restore and a full restore
that brought the schema back, it dropped the live schema. The restore now marks its
schema with a comment holding a token from the record, inside its transaction; a
pending record is undone only when the schema carries it.

**Shared tables named outside Django.** `tests/orgs/test_backup_shared_tables.py`
fails when a shared model holding an account or an organization is not in
`SHARED_TABLES`, or a column `backup.py` names is gone.

**Not done: telling one environment's dumps from another's.** A dump is accepted
by its name, whose prefix is `POSTGRES_DB`; `pulse` in every stack, so a
development dump imported on the production host would be restored there.

| Guard | Gives | Costs |
| --- | --- | --- |
| **None yet; `make restore-check` names every organization in the dump, with its slug and public id** | nothing to set or override | it relies on the operator knowing the organizations, and after a lost disk there is nothing beside them to compare with |
| The cluster's system identifier, stored with each dump, an override on import | a dump from another cluster refused | a new cluster has a new identifier, so the lost-disk path, the one `make backup-import` is for, always needs the override, and an override always typed protects little |
| An environment label (`PULSE_ENVIRONMENT`), optional: checked only when set | refuses another labelled stack's dumps | one more setting, protecting only hosts that set it; development and production share the name `pulse` today, so it would have to be set on both |

Declined for now: one stack per host, and dumps reach another host only by hand.

### When to revisit

- **A second environment's dumps can reach this host** (a staging stack, dumps
  copied between hosts by a script): label each dump with its environment and
  refuse another's.
- **The dumps near the volume's free space**: N + 1 daily dumps of the whole
  database are kept; lower `PULSE_BACKUP_KEEP_DAYS`, or move the dumps off the host.
- **Pulse is deployed other than by Compose on one host** (Kubernetes, a managed
  service, a staging host that builds from source): choosing the files by
  `PULSE_VERSION` no longer describes it; the runbook's commands move to that
  platform's, and `backup`'s image is published with the release.
- **The checkout and the running release drift apart** (an operator updates one
  without the other, or `backup.py` needs a change a release does not have):
  publish `backup`'s image with the release.
- **The health check is watched by nothing**: when a monitor of the host exists,
  alert on `backup` unhealthy or restarting.
- **A dump takes more than an hour**: the 3-hour timeout is then near; dump per
  schema, or move to WAL archiving (above).
- **A shared model holding an account or an organization lands**: its test fails;
  restore its rows with the organization, or leave them out there, with the reason.

## Amended 2026-12-02: sessions

Sessions ([ADR 0030](0030-sessions.md)) add three shared tables holding an
account's rows: `sessions`, `refresh_tokens` and `account_events`.

**A full restore** brings them back as the dump had them: a session ended after the
dump is open again, and a refresh token used since works once more. A7 of the
runbook runs `make end-sessions` right after `make up`, and everyone logs in again.
Not earlier: it runs in the `api` container, and a dump from before sessions has no
`sessions` table until `migrate_all`.

| An account a restore of one organization brings back | Gives | Costs |
| --- | --- | --- |
| **Without its sessions, refresh tokens and account events; the undo's delete of the account takes those made since with it (`ON DELETE CASCADE`)** | no session or refresh token from before the dump works again; `backup.py` unchanged | the account's activity from before the dump is gone; it logs in again |
| With them | its activity comes back | the sessions open in the dump open again, with refresh tokens someone may still hold |

`tests/orgs/test_backup_shared_tables.py` names the three tables as left out, and
checks their cascade.

### When to revisit

- **Someone needs an account's activity from before a restore** (an investigation
  that spans it): restore its `account_events` with it, never its sessions.
- **The seconds between `make up` and `make end-sessions` matter** (a theft known at
  the time of the restore): end the sessions in the restored database before Pulse
  starts, as a step of `make restore`.

## Amended 2026-12-02: the locks of a dump, with teams

Teams add two tables to every organization's schema and to the template
(`teams` and `team_members`, [ADR 0034](0034-teams.md)), each with its sequence.
Measured on 2026-12-02 with two organizations and the dump held on its output:
227 relation locks, 16 per organization (its 8 tables and their 8 sequences), 16
for the template, 21 for `public` (5 more than in November: the sessions work
added tables there) and 158 on the catalog. So a dump needs 16 x organizations +
195: with `max_locks_per_transaction=512`, about 3,200 organizations, and about
390 with the default. Nothing else changes: the dump and a restore of one
organization carry its teams with its monitors, as a test of the restore showed
(its team, its lead and a monitor's team came back with the schema).

**When to revisit:** as above, with these numbers: raise the setting before the
organizations near 3,200, or before the next tables per organization bring the
count per organization up again.

## Amended 2026-12-03: invites

"Invites and role changes" ([ADR 0040](0040-invites-without-email.md)) adds a
shared table, `invites` (an organization's invites, each naming the account that
made it), and a column, `memberships.invited_by_id`.

| An organization a restore of one organization brings back | Gives | Costs |
| --- | --- | --- |
| **Without its invites; the undo's delete of the organization takes those made since with it (`ON DELETE CASCADE`), and its delete of an account empties their `created_by_id` (`ON DELETE SET NULL`)** | an invite used or revoked after the dump never works again; `backup.py` unchanged | the pending invites from before the loss are gone: the owner and admins make them again |
| With them | the pending invites come back | an invite revoked since works again until it expires, and `backup.py` gains a fourth table, its conflicts and its undo |

`tests/orgs/test_backup_shared_tables.py` names `invites` as left out, and now
accepts a reference the database empties (`DB_SET_NULL`) as well as one it
deletes: neither stops the undo.

`memberships.invited_by_id` travels with the memberships, which `backup.py` copies
whole. It names an account that was a member of the organization when it invited,
so that account is among the members' accounts the restore brings back, or it is
null. A dump made before this release has no such column: `make restore-tenant`
refuses it as from another version of Pulse, as for any change of a shared table's
columns. For the 7 days the dumps are kept, restore such a dump whole, or wait for
one made after the release.

**A full restore** brings invites back as the dump had them: an invite revoked after
the dump works again until it expires, at most 7 days after it was made, and one
used since works again for the same person, whose membership the restore removed.
A7 of the runbook says so: the owner and admins see the pending invites in `GET
/t/<slug>/invites/` and revoke any they had revoked.

A dump also locks `invites` and its sequence: `public` now holds 23 tables and
sequences (counted in `pg_class`, against the 21 measured above), so a dump needs
16 x organizations + 197 locks.

### When to revisit

- **A full restore of a dump younger than 7 days in production, or a revoked
  invite reported working after one**: revoke every pending invite as a step of
  A7, as `make end-sessions` ends the sessions.
- **Owners ask for their pending invites after a restore of their organization**:
  restore the invites not used or revoked since, which needs the running
  database's view of them.
- **Members can be removed**: they can since 2026-12-26 (the amendment of that day,
  below).

## Amended 2026-12-10: supply-chain checks

The backup image starts from `postgres:16@sha256:<digest>` and runs
`apt-get upgrade` before installing Python: the official image lags Debian's
security fixes (35 fixable High on 2026-12-10), and this image holds every dump
and the database login. The upgrade may move the `postgresql-16` client to a
newer minor; pg_dump only needs the server's major, which Dependabot never moves
(its ignore rules). CI scans the image and fails on a fixable High or Critical
([ADR 0043](0043-supply-chain-checks.md)).

## Amended 2026-12-10: the operator log

`public.operator_events` comes back with `public` at a whole-database restore,
rewinding it to the dump. `restore-tenant` does not copy the dump's operator
events: the live log outlived the organization and only grows. It writes one
event itself, `organization.restored_from_dump` (the dump, the public id, the
shared rows it added), and its undo writes `organization.restore_undone`, each
in the transaction of what it records, naming `PULSE_OPERATOR` or the login
`make` passes. An organization's audit entries are in its schema and come back
with it as of the dump ([ADR 0044](0044-audit-log.md)).

## Amended 2026-12-14: sealed secrets and the restore check

Destinations keep their credentials sealed with `PULSE_SECRETS_KEY`
([ADR 0046](0046-destinations.md)), so a restored database is usable only with
that key. The backup image still never receives a Pulse key: the dumps and the
key that opens their secrets stay apart. `make restore-check` therefore runs in
three steps: `backup.py check --keep` restores and compares as before and leaves
`<db>_restore_check`; `check_secrets` runs against it in the api image, which
holds the key; `backup.py drop-check` drops it whatever that answered, and the
target fails when a secret did not open. The service still drops a check
database a killed run left, at its start. docs/RESTORE.md puts the key back
before Pulse starts on a restored database.

Options: (a) the decrypt step in the api image (chosen): no key crosses to the
dumps' side; the cost is a second container and a database kept between two
steps; (b) the key in the backup container: one step, but a stolen backup
container or volume would then hold both; (c) no check at restore: a wrong key is
found only when an alert fails to send.

When to revisit: as for this ADR, and when the key moves to a key management
service (ADR 0046).

## Amended 2026-12-14: the backup image is published ([ADR 0053](0053-deployment-artefact.md))

The table "Where a release host's `backup` comes from" now takes its second option: the release publishes
`ghcr.io/<owner>/pulse-backup:<tag>` and `compose.release.yaml` runs it, so the checkout no longer has to
match the release for `backup`. After a rollback to a release that published none (v0.2.0),
`PULSE_BACKUP_VERSION` keeps the backup image of the release that migrated the database.

## Amended 2026-12-14: off-site copies

Each dump is copied off-site, encrypted, by the `backup` service when
`PULSE_BACKUP_OFFSITE_REPOSITORY` is set in `.env.backup`, and `health` fails when
that copy fails or goes stale: [ADR 0052](0052-offsite-backups.md). `make
backup-export` and `make backup-import` stay, for a copy by hand.

## Amended 2026-12-15: second factors

"A second factor for owners and admins" ([ADR 0056](0056-mfa.md), D10) adds two
shared tables that belong to an account: `mfa_factors` (its TOTP secret, sealed with
`PULSE_SECRETS_KEY`) and `mfa_recovery_codes` (their SHA-256).

| An account a restore of one organization brings back | Gives | Costs |
| --- | --- | --- |
| **With its factor and recovery codes as the dump had them, under new ids** | a restored owner or admin is as protected as before, and logs in with the same app | the factor opens only with the `PULSE_SECRETS_KEY` of the dump's time (or that key as `PULSE_SECRETS_KEY_PREVIOUS`); without it, the recovery codes (hashes, not sealed) still log the person in, and a new factor takes `make mfa-reset`. A factor removed or moved to a new phone, or codes used, between the dump and the account's loss come back |
| Without them | `backup.py` unchanged | the restored owner or admin sets up a factor again, an enrolment only as strong as the password |

`backup.py` names them `ACCOUNT_TABLES`. They come back only for the accounts the
restore adds, in the same transaction, after the accounts; an account still in the
database keeps its own factor, or stays without one. Only a confirmed factor comes
back: one still waiting for its first code grants nothing, and the person starts
that enrolment again. Their ids are taken anew: nothing refers to them,
and an id may have been handed out since the dump. The plan says which accounts
come back with their factor and names the key that sealed them by its key id
(ADR 0046); after `make migrate`, `make check-secrets` says whether this
installation opens them (docs/RESTORE.md, B8). The plan, the operator event and the
undo's record count the same factors. The undo needs nothing of its own: deleting an
account it added deletes its factor and codes (`ON DELETE CASCADE`, which
`tests/orgs/test_backup_shared_tables.py` now checks).

A dump made before ADR 0056 has neither table. The restore treats them as empty
and goes on, unlike a shared table whose columns differ: their absence changes
nothing the restore reads, and the accounts come back as before, without a factor.
A dump whose `mfa_*` tables have other columns is refused, as for any shared table.

### When to revisit

- **A third table of an account's own** (a second factor of another kind, such as
  WebAuthn): add it to `ACCOUNT_TABLES`; the shared-table test fails until then.
- **The secrets key moves to a key management service** (ADR 0046): the plan's
  line about the dump-time key changes with it.

## Amended 2026-12-17: the locks of a dump, measured again

Since the measure of 2026-12-02, every organization's schema has gained tables and
sequences (API keys, the audit log, destinations, notifications, deliveries and
their attempts, among others). Measured on
2026-12-17 on a development database (Postgres 16, `max_locks_per_transaction=512`,
`max_connections` 100), with the dump held on its output and the locks of the
`pg_dump` session counted in `pg_locks`: 266 locks with one organization, 606 with
eleven. Each organization's schema accounts for 34 (18 tables, `django_migrations`
included, and 16 sequences), the template for 34, `public` for 36, the catalog for
161, and one is not on a relation. So a dump needs 34 x organizations + 232: about
1,500 organizations with `max_locks_per_transaction=512`, and about 180 with the
default.

**When to revisit:** the signals above, with these numbers: the count above half
of the lock table is about 750 organizations today; raise the setting, or dump in
parts, before then, and measure again whenever a migration adds a table or a
sequence to the tenant schema.

## Amended 2026-12-26: the locks of a dump, 42 for each organization

The tenant schema gained four tables and four sequences since 2026-12-17. Measured on 2026-12-26 the same way
(Postgres 16.16, `compose.yaml`'s settings): 280 locks with one organization, 700 with eleven. Each organization
accounts for 42 (22 tables, `django_migrations` included, and 20 sequences), and 238 are for `public`, the template
and the catalog. So a dump needs 42 x organizations + 238: about 1,210 organizations with
`max_locks_per_transaction=512`, and about 150 with the default. These counts are a floor: Postgres also sizes the
table by its own processes and lets it grow into spare shared memory, which is no room to plan on.

Past the limit `pg_dump` fails with `out of shared memory`: no new backup is made and `backup` turns unhealthy.
Another session that needs a new slot at that moment can be refused too. This is not `/dev/shm`,
so `shm_size` ([ADR 0053](0053-deployment-artefact.md), amended 2026-12-26) does not help.

| `max_locks_per_transaction` | Slots | Organizations | Shared memory (`postgres -C shared_memory_size`) |
| --- | --- | --- | --- |
| 64, the default | 6,400 | 150 | 143 MB |
| **512** (kept) | 51,200 | 1,210 | 163 MB |
| 1,024 | 102,400 | 2,430 | 187 MB |

**When to revisit:** a dump takes half of the slots, at about 600 organizations. That now comes before beat's tick
reaches its budget (about 750, ADR 0026). Raise the setting to 1,024 then. `tests/orgs/test_dump_locks.py` fails when the
tenant schema gains or loses a table or a sequence, until README and ARCHITECTURE.md give the new count.

## Amended 2026-12-26: people who left

People can now leave an organization ([ADR 0014](0014-ownership.md), amended the same
day), so a dump can disagree with the database about who is a member, and a membership
can name an account that is no member. `make restore-tenant` does this, in its one
transaction:

- **`invited_by_id`, `removed_by_id` and `former_user_id` (whose an ended membership was)
  of the memberships it brings back are emptied when the database lacks the account they
  name, or has another person's under that id (told apart by `created_at`, as for
  members), and so is the organization's `deleted_by_id`.** Otherwise the foreign key fails at
  the commit. The alternative, bringing those accounts back too, gives a login to
  someone who is no member of the organization being restored.
- **A membership that ended since the dump stays ended**, when the organization's row
  is still there. The restored schema may name it as a monitor's contact or in a team:
  those contacts are cleared and those places deleted, as its end left them.
- When the organization's row is gone and comes back, its memberships come back as the
  dump has them, ended ones ended, without the accounts of those; the plan marks them `ended`.

`make restore` (the whole database) names, among the access the dump gives back, the
memberships that ended since.

When to revisit: someone needs the contacts and teams a removed person had: the audit
entry of their removal lists the ids; a tool that reads it is not built.
