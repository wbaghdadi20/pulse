# Restoring Pulse from a backup

The `backup` service dumps Pulse's whole database at 02:00 UTC, then every
`PULSE_BACKUP_INTERVAL_HOURS` (24), into its own volume, `backups`, and keeps
`PULSE_BACKUP_KEEP_DAYS` (7) of dumps, never removing the newest. A dump is one
file, `pulse-<UTC start time>.dump`, made by `pg_dump --format=custom` while Pulse
runs ([ADR 0029](adr/0029-backups.md)).

There are two ways back, each a list of steps to follow in order: **A** puts the
whole database back, **B** brings back one organization alone while every other
one keeps its data. Every command is a make target, run in the repository's root
folder on the machine Pulse runs on. Next to each step is the one that undoes it.

## Before you start

- **What a restore loses.** Everything written after the dump was made: up to one
  interval (a day). A dump older than a deletion brings the deleted data back:
  restoring Tuesday's 02:00 dump brings back a monitor deleted at 10:00 that day.
- **Ids are not handed out twice.** Every sequence the restore brings back moves
  1,000,000 ids ahead, so an alert, an incident, a monitor or an account created
  after the dump never has its id given to a new one: an alert receiver that drops
  repeated alert ids drops nothing new, and a token of an account the restore took
  away stops working instead of naming another account.
- **What a dump does not hold.** The keys in `.env`: `PULSE_JWT_SECRET` (signs
  login tokens), `DJANGO_SECRET_KEY` and `PULSE_WEBHOOK_SECRET`. They are kept in
  `.env` on the host, and in production in the deployment's secret store, never
  in the database. Keep a copy of them apart from the dumps. A restore works with
  any `.env`; with another `PULSE_JWT_SECRET`, access tokens issued before stop
  working, but refresh tokens are not signed with it and keep working: A7 ends
  every session either way (passwords are in the dump).
- **Where the dumps are.** In the `backups` volume, on the same disk as the
  database; `make backup-export DIR=<folder>` copies them to a folder that is
  backed up elsewhere (README, _Backups_). If the disk is gone, A2 brings one back.
- **Room on the disk.** A2 and A4 restore a second copy of the database next to
  the first: the disk needs free space at least the size of the database.
- **Waiting.** A make target that starts while a dump is being written prints
  `Waiting for a dump or restore in /backups to finish...` and goes on after it.
- **Old dumps go.** Each new dump removes those older than
  `PULSE_BACKUP_KEEP_DAYS` (7 days), maybe the one you mean to restore from. The
  copy made by `make backup-export` stays.
- `FILE=` is a dump's name as `make backups` lists it (A2's is a path). `ORG=` is
  the slug of the organization (`acme`), never its schema (`org_acme`).

## A. The whole database

After a lost disk, or a mistaken change across organizations. After a bad
migration, first deploy the release from before it (README, _Releases_, _Running
one_), so that A6 does not apply it again.

| Step | Command | What it does | Undo |
| --- | --- | --- | --- |
| A1 | `make down` | Stops Pulse, its `backup` service and `shop`, so nothing writes to the database and no new dump removes an old one. The data is kept. | `make up` |
| A2 | `make backup-import FILE=<path of the .dump>` | Only if the disk was lost with the dumps: copies a dump from the copy kept elsewhere into the `backups` volume. Refused for a dump of another database, or one already there. | nothing to undo: the volume holds one more dump |
| A3 | `make backups` | Lists the dumps, oldest first, with their time and size. Choose the newest one made before the problem. | nothing changed |
| A4 | `make restore-check FILE=<dump>` | Restores the dump into a new database, `pulse_restore_check`, prints the rows of every table in `public` and in every organization's schema next to Pulse's database now, then drops it. Tables that differ are marked: rows written or deleted since the dump; after a lost disk every one, with `-` on Pulse's side. If it fails, choose another dump. | nothing changed |
| A5 | `make restore FILE=<dump>` | Renames Pulse's database to `pulse_before_restore`, restores the dump into a new database, `pulse_restoring`, moves its sequences ahead, and only then renames it to `pulse`. Prints the rows of every table next to `pulse_before_restore`'s. Refused while anything is connected to Pulse's database, or while a `pulse_before_restore` is left from a restore before. If the restore fails or is stopped, the old database is put back; if the machine dies halfway, Pulse has no database at all (it does not start) until the undo. | `make restore-undo`: drops the restored database, with everything Pulse wrote to it since A6, and renames `pulse_before_restore` back |
| A6 | `make up` | Applies the migrations the code has and the dump lacks (`migrate_all`), then starts Pulse and `backup`. `backup` dumps the restored database at once if its newest dump is older than an interval. | `make down`, then A5's undo |
| A7 | `make end-sessions` | Ends every session the dump brought back: one revoked since the dump, as a thief's is, would be open again, and a refresh token used since would work once more. Prints how many. Everyone logs in again; their latest refresh tokens are unknown to the restored database anyway. | none: people log in again |
| A8 | `make status ORG=<slug>` | For one organization with a public monitor: its status page answers with its monitors, from the restored data. | nothing changed |
| A9 | `make logs SERVICE=worker` | Shows checks running again (`monitor <id> ok=...`) and alerts sent (`alert <id> sent`). Ctrl+C stops following. | nothing changed |
| A10 | `make restore-done` | Drops `pulse_before_restore`. Only once the restored database is the one to keep: after this there is no going back. | none |

## B. One organization

After an organization's schema was dropped by mistake, with or without its row in
`organizations`. The others keep every change they made since the dump. Rows
deleted by mistake inside a schema that still exists are not brought back this
way: B refuses a schema that exists, and A takes every organization back to the
dump.

| Step | Command | What it does | Undo |
| --- | --- | --- | --- |
| B1 | `make backups` | Lists the dumps. Choose the newest one made before the problem. | nothing changed |
| B2 | `make restore-check FILE=<dump>` | As A4. The organization's tables are listed as `org_<slug>.<table>`; on Pulse's side they show `-`, its schema being gone. | nothing changed |
| B3 | `make restore-tenant FILE=<dump> ORG=<slug>` | In one transaction, while Pulse runs: creates the organization's schema, restores it from the dump, and moves its sequences ahead. If the organization's row is gone too, it comes back with its memberships and those of its members' accounts that are missing, all with their ids. If the row is still there, the shared tables are left as they are: a member removed since stays removed, and a membership deleted along with the schema does not come back. Rows already there are never changed: an account that changed its password since keeps the new one. Refused if the schema exists, if the slug, a member's email or a member's account id belongs to someone else now, or if the dump is from a version of Pulse whose shared tables had other columns. Signups wait for its last moments (Pulse's clone lock), and answer 503 if that takes longer than `PULSE_SIGNUP_LOCK_TIMEOUT_MS` (2 s). Until B4, Pulse checks the organization on the dump's tables. | `make restore-tenant-undo ORG=<slug>`: drops the schema, with everything Pulse wrote to it since B3, and deletes the shared rows B3 added, nothing else; an account that joined another organization since is kept. Refused if the schema or the organization is no longer the one B3 restored. If B3 had added the organization's row, then `make down` and `make up`: an `api` process that served `/t/<slug>/` since remembers its schema and would answer 500 |
| B4 | `make migrate` | Applies the migrations the code has and the dump lacks, in that schema too. If it stops with `a lock was not granted`, a dump is being written: run it again once `make logs SERVICE=backup` shows `dump ... written`. | B3's undo |
| B5 | `make status ORG=<slug>` | Its status page answers with its monitors. | nothing changed |

## Done once

The date and the results of the last restore of each kind, by following this
page. A restore is tried again when this page or the backup service changes.

Both were done on a stack of their own, not the default one: the same make
targets with `DEV` pointing at another Compose project
(`make DEV="docker compose --env-file <its env> -f compose.yaml -f <its override>" SHOP=: <target>`),
so `shop` was not stopped or started (`SHOP=:` makes its commands do nothing),
and the command of `make status` was typed with that stack's port instead of
8100. Data: `acme`, `globex` and `initech`, five accounts, six memberships (one
account in two organizations), about 40,000 checks.

### 2026-11-25: A, the whole database, after a lost disk

- Before: Pulse stopped, `make backup` made `pulse-20261125T110507Z.dump`
  (1.4 MB), `make restore-check` on it gave 32 tables, 0 differ, and
  `make backup-export` copied it to a folder outside Docker.
- The disk was lost: both volumes, `pgdata` and `backups`, deleted.
- A1 to A9 as written then, before ending every session became A7. A2 imported the dump; A3 listed it alone. A4 showed every
  table `-` on Pulse's side. A5 restored all 32 tables, and their rows were the
  counts of the database before the loss, table by table (`public.users` 5,
  `public.memberships` 6, `org_globex.checks` 39,988, ...). A6 made no dump: the
  imported one was less than a day old.
- After A6: three owners logged in (200 each), among them the account in two
  organizations. A monitor on a failing target opened an incident, and the
  catcher received `incident.opened` from `acme` with `alert_id` 1,000,008, past
  the gap, where without it the next id would have been 7. A9 dropped
  `pulse_before_restore`.
- The first try of this run found a bug, fixed since: `make backup-import` on a
  new volume left the volume's lock file to root, and A5 failed on it.

### 2026-11-25: B, one organization, after its schema was dropped

On the same stack, Pulse running.

- `make backup` made `pulse-20261125T110828Z.dump`. Then Globex got a new monitor,
  "after the second dump", and Acme's schema was dropped with
  `DROP SCHEMA org_acme CASCADE`. `/t/acme/status` answered 500.
- B1 to B5 as written. B2 listed `org_acme`'s tables in the dump and `-` in Pulse.
  B3 restored `org_acme` and added no shared row: the organization, its
  memberships and its accounts were still there. B4 had nothing to apply. B5:
  Acme's status page answered with its 3 monitors again.
- Globex kept "after the second dump": 12 monitors against the dump's 11.
- Earlier the same day, on an earlier version of B3: the whole organization
  deleted (its memberships, an account in Acme only, its row and its schema). B3
  added 1 account, 1 organization and 3 memberships with their ids, and the
  deleted account logged in again; B3's undo removed exactly those and the schema
  and kept the account that was still there; B3 again brought them back; B3 with
  the schema present was refused. The same cases are tests now
  (`backup/test_backup.py`).

### 2026-11-25: during a dump

With `acme` and `globex`, a dump stopped halfway (`pg_dump` paused, its session
holding its 213 locks): `make migrate` with a migration to apply failed after
5.97 s with `Migrating org_globex failed ... a lock was not granted within 5000
ms`, and applied once the dump was done. A signup took 0.23 s (201), and its
organization was in the next dump and not in that one. The hourly roll-up ran to
the end. On a 1.6 MB disk a dump failed with `No space left on device`, its
partial file was removed, and the earlier dump stayed.
