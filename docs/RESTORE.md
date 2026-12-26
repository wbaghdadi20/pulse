# Restoring Pulse from a backup

The `backup` service dumps Pulse's whole database at 02:00 UTC, then every
`PULSE_BACKUP_INTERVAL_HOURS` (24), into its own volume, `backups`. It keeps the
newest dump at least `PULSE_BACKUP_KEEP_DAYS` (7) days older than the latest one,
and every dump after it. A dump is one file, `pulse-<UTC start time>.dump`, made
by `pg_dump --format=custom` while Pulse runs ([ADR 0029](adr/0029-backups.md)).

When `.env.backup` names an off-site repository, each dump is also copied there,
encrypted ([ADR 0052](adr/0052-offsite-backups.md)).

There are two ways back, each one list of steps to follow in order: **A** puts the
whole database back, **B** brings back one organization alone while every other
one keeps its data. **After a lost host**, the steps before A start on a new
machine from the off-site copy. Every command is a make target, but B7's log search and API
call and B8's key id, run in the repository's root folder on the machine Pulse runs on. Each step says how to undo it.

## Before you start

- **On the production host, `PULSE_VERSION` is set in `.env`**, as for running a
  release (docs/DEPLOY.md, _Running one_); exported works too, but a new shell or `sudo`
  loses it. The make targets then run `deploy/release compose`, which is
  `docker compose -f compose.yaml -f compose.release.yaml` on the released images by
  the digests the release published, checked first (docs/DEPLOY.md, _Running one_,
  step 3), and leave `shop` alone; without it they run the development stack, which
  builds its image from the checkout. Each target prints the commands it runs: its
  Compose lines start `deploy/release compose`, and `shop`'s print as `:`.
  The checkout is the tag `PULSE_VERSION` names, or newer: the Compose files and
  the make targets come from it, and `backup` runs the release's `pulse-backup`
  image (docs/DEPLOY.md, _Running one_). A host on v0.2.0 keeps the v0.2.0 checkout, since
  no `pulse-backup:v0.2.0` was published.
- **What a restore loses.** Everything written after the dump was made: up to one
  interval (a day; an hour in production), more if the newest dumps went with the
  disk and their off-site copies had not been made.
- **A dump older than a deletion brings the deleted data back.** Restoring
  Tuesday's 02:00 dump brings back a monitor deleted at 10:00 that day, and an
  account or a membership removed since.
- **Ids are moved ahead, a heuristic.** Every sequence a restore brings back moves
  `ID_GAP` (1,000,000) ids ahead, so that an alert, a monitor or an account created
  after the dump does not have its id handed out again: an `alert_id`, `monitor_id`
  or `incident_id` a receiver has stored names nothing new, and a token of an
  account the restore took away does not name a new account. (Receivers drop repeats
  by another id: [README, _Alerts_](../README.md#alerts).) It is not a guarantee:
  if more than a million ids of one table were handed out between the dump and the
  restore, some would be handed out again. Ids are never reused on purpose.
- **Public ids come back as they were.** An organization's public id (the
  `organization_id` of API answers, alert payloads and logs) is read from the dump;
  no step of a restore makes a new one, so receivers, logs and widgets go on naming
  the same organizations.
- **What a dump does not hold: the keys.** `PULSE_JWT_SECRET` (signs login
  tokens) and `DJANGO_SECRET_KEY` are kept in `.env` on the
  host, and in production in the deployment's secret store, never in the database.
  Keep a copy of them apart from the dumps. A restore works with any `.env`; with
  another `PULSE_JWT_SECRET`, tokens issued before stop working and everyone logs
  in again (the password hashes are in the dump).
- **The secrets key comes back before Pulse starts.** A dump holds every webhook's
  and Slack destination's URL and signing secret sealed with `PULSE_SECRETS_KEY`.
  Put that key in `.env`, and `PULSE_SECRETS_KEY_PREVIOUS` too if a key change was
  under way when the dump was made, from where it is kept apart from the dumps,
  before A7 starts Pulse. A4 opens every secret of the dump with it: `failing`
  above 0 means `.env` holds another key, unless the failing rows are only those
  an earlier B8 left at its exit (B8, _When `remaining` never reaches 0_), which no
  key opens. B runs beside Pulse, whose key opens an
  organization's restored secrets if the key has not changed since the dump; after
  a change, run `make reencrypt-secrets` with the old key as
  `PULSE_SECRETS_KEY_PREVIOUS` once B is done. Without the right key Pulse
  starts, and those destinations cannot be read or sent to; if every copy of the
  key is lost, they are entered again (README, _The secrets key_).
- **The keys to the off-site copy are not in it either.** `.env` and `.env.backup`,
  every variable in both (today `PULSE_JWT_SECRET`, `DJANGO_SECRET_KEY`,
  `PULSE_SECRETS_KEY`, `PULSE_WEBHOOK_SECRET`, `POSTGRES_PASSWORD`, the mail
  relay's login, the
  repository's address and password, and the storage's credentials), are kept in
  acksession's secret store, with a sealed copy apart from both the server and the
  backups. **Losing `PULSE_BACKUP_OFFSITE_PASSWORD` makes every off-site copy
  unreadable**: no one, the operator or the storage's, can read them again.
- **Where the dumps are.** In the `backups` volume, on the same disk as the
  database, and, when `.env.backup` names one, in the off-site repository:
  `make backups-offsite` lists the copies there. `make backup-export DIR=<folder>`
  copies the local ones to a folder by hand (README, _Backups_). If the disk is
  gone, A2 brings one back.
- **A drill never writes to production's copies.** On a machine that rehearses
  these steps, H1 sets `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true` and H2 checks it:
  that machine lists and fetches, and never uploads its own dumps, checks, prunes
  or unlocks, whatever its login may do. Where the storage offers one, its login
  also cannot change the copies (an S3 key that may only get and list); listing
  and fetching take no lock.
- **Copies hidden behind delete markers (S3-compatible storage).** If someone with
  the server's storage key "deleted" copies, the bucket still holds their versions until the lock ends:
  `make backups-offsite` shows fewer copies than expected, or none. Removing the
  delete markers with the provider's console or CLI brings them back; that is done
  by hand, by whoever administers the bucket.
- **Room on the disk.** A4, A5 and B2 restore a second copy of the database next
  to the first, B2 while Pulse runs: the disk needs free space at least the size of
  the database, or Postgres, and Pulse with it, stops when the disk fills.
- **A dump is run as SQL.** Restoring one runs its contents as the database's
  owner: restore only the service's own dumps, and the copies of them kept
  elsewhere with the same care as the database.
- **Changes ask first.** B4, which writes into the database Pulse is running on,
  and the steps that drop data for good (the undos and A10) print what they would
  do and change nothing until they are run again with `CONFIRM=yes`, typed on the
  command line. A5 needs Pulse stopped and keeps the old database; neither it nor
  A6 asks. A6 empties Redis's task queue, cache and locks: right after A5 they
  belong to after the dump; at any other time it throws away tasks waiting to run,
  and leaves `api`, `worker`, `deliveries`, `scheduler` and `beat` stopped.
- **Names.** The databases are named after `POSTGRES_DB` (`pulse` here):
  `pulse_before_restore`, `pulse_restoring`, `pulse_restore_check`.
- **Waiting.** A make target that starts while a dump is being written prints
  `Waiting for a dump or restore in /backups to finish...` and goes on after it.
- **Old dumps go.** Each new dump removes those older than the newest dump at
  least `PULSE_BACKUP_KEEP_DAYS` older than it, maybe the one you mean to restore
  from. The copy made by `make backup-export` stays.
- `FILE=` is a dump's name as `make backups` lists it (A2's is a path). `ORG_ID=` is
  the organization's public id (`0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00`), never its
  slug, which may belong to another organization since the dump, and never its
  schema (`org_17`).
  `make restore-check` prints every organization in the dump with its slug and
  public id.

## After a lost host

The server, its disk or its account is gone, with the dumps in its volume. On a
new machine with Docker, the commands typed in the repository's folder:

1. **H1. The checkout and the secrets.** Clone the repository and check out the tag
   `PULSE_VERSION` names (the release production ran). Put `.env` and
   `.env.backup` from the secret store in the repository's folder, as they were.
   **On a machine that only rehearses this** (production still runs), add the
   line `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true` to its `.env.backup`, and use there
   a login that cannot change the copies where the storage has one (an S3 key
   that may only get and list). Such a machine goes no further than A6 (step 4).
   Undo: delete the folder.
2. **H2. `make backups-offsite`.** Lists the copies off-site, oldest first, with
   their time and size, through a new `backup` container (no database needed).
   On a rehearsal machine, the first line `backup.py` prints (after the
   `docker compose ... run` command `make` echoes and Compose's lines about
   volumes, networks and containers, each starting with a space) must be
   `off-site fetch only: PULSE_BACKUP_OFFSITE_FETCH_ONLY is true, ...`: if it is not, stop and fix H1
   before anything else, or this machine's dumps go to production's repository.
   `Refused: wrong repository password` or `no repository at the configured
   address`: `.env.backup` is not the one production used, or, on S3-compatible
   storage, the repository's own files were overwritten: bring their previous
   versions back with the provider's version tools, as for delete markers below.
   Undo: nothing changed.
3. **H3. `make backup-offsite-fetch FILE=<dump|latest>`.** Brings that dump, or the
   newest one, into this machine's `backups` volume, whole or not at all, mode
   0600; restic authenticates every byte. `make backups` now lists it. Refused for
   a name that is not a dump of this database, one already in the volume, or one
   not off-site. Undo: nothing to undo; the volume holds one more dump.
4. Then A3 onward: `make restore-check`, `make restore` (on this machine's new,
   empty database), and the rest of A. B works the same way for one organization.

   **On a rehearsal machine, A3 to A6 only.** A4 is the proof: the dump restores,
   every table is there, and production's key opens its secrets. Stop after A6:
   A7's `make up` would start `worker`, `deliveries`, `scheduler` and `beat` with production's `.env`, and
   send every alert to the organizations' webhooks, Slack channels and mailboxes,
   signed with their secrets, mail through production's relay, and check every
   customer's monitor from this machine. To see Pulse run on the restored data too (A7 to A10, B), first take
   from this machine's `.env` every means of reaching anyone, on the host, in the
   repository's folder:

   ```bash
   sed -E -i \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_SECRETS_KEY[[:space:]]*[=:].*|PULSE_SECRETS_KEY=$(python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_SECRETS_KEY_PREVIOUS[[:space:]]*[=:].*|PULSE_SECRETS_KEY_PREVIOUS=|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_WEBHOOK_SECRET[[:space:]]*[=:].*|PULSE_WEBHOOK_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(50))')|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_WEBHOOK_URL[[:space:]]*[=:].*|PULSE_WEBHOOK_URL=http://127.0.0.1:9/rehearsal|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_EMAIL_HOST[[:space:]]*[=:].*|PULSE_EMAIL_HOST=|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_EMAIL_USER[[:space:]]*[=:].*|PULSE_EMAIL_USER=|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_EMAIL_PASSWORD[[:space:]]*[=:].*|PULSE_EMAIL_PASSWORD=|" \
     -e "s|^[[:space:]]*(export[[:space:]]+)?PULSE_VERSION[[:space:]]*:[[:space:]]*|PULSE_VERSION=|" \
     .env
   ```

   `sed -E -i` rewrites `.env` in place. Each `-e` replaces a line that starts
   with the setting's name, after spaces or `export ` if any, followed by `=` or
   `:` with spaces around it if any, with `NAME=<new value>`. A form it does not
   match is caught by the check below. The last `-e` keeps `PULSE_VERSION`'s value
   and only rewrites `PULSE_VERSION: <tag>` as `PULSE_VERSION=<tag>`: `make` reads
   `PULSE_VERSION` only with `=`, and without it would run the development stack,
   built from this checkout, instead of the release. Every way Pulse reaches
   outside, and what stops it here:

   | Way out | Stopped by |
   | --- | --- |
   | Alerts, to each organization's destinations: webhooks and Slack channels | a new `PULSE_SECRETS_KEY` (README, _The secrets key_) and no previous one: their URLs and secrets, sealed with production's key, cannot be opened, so each delivery to one ends `failed` (`cannot_decrypt`) before any request |
   | Alerts to mailboxes; mail: invitations, owner invitations, password resets | `PULSE_EMAIL_HOST` blank turns mail off: each alert mail is tried again (`mail_off`) until its retry window ends; the relay's login goes too |
   | Alerts of a release before 0.3.0, every one to `PULSE_WEBHOOK_URL` | the address becomes port 9 of the worker's own container, where nothing listens: each alert fails, is tried `PULSE_ALERT_MAX_ATTEMPTS` times and ends `failed`. Such a release refuses to start with it blank. A new `PULSE_WEBHOOK_SECRET` too, so nothing this machine signs passes for production's. A later release reads neither, and a `.env` without them is left as it is |
   | Monitor checks, one request to each monitor's address | nothing: they run from this machine as production's do, which is expected, and the incidents they open stay here |
   | The off-site copy: uploads, checks and prunes in production's repository | H1's `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true`, checked in H2 |

   Type the rest of the rehearsal in this same shell. Ask Compose what the release's stack will use:

   ```bash
   deploy/release compose config --format json | jq '(.services.worker.environment // {}) as $w | {webhook_is_rehearsal: (($w.PULSE_WEBHOOK_URL // "http://127.0.0.1:9/rehearsal") == "http://127.0.0.1:9/rehearsal"), mail_host_empty: (($w.PULSE_EMAIL_HOST // "") == ""), mail_user_empty: (($w.PULSE_EMAIL_USER // "") == ""), mail_password_empty: (($w.PULSE_EMAIL_PASSWORD // "") == "")}'
   ```

   `config --format json` prints the stack as Compose resolves it from `.env` and
   this shell, whatever form `.env` uses; `jq` turns it into four answers, never
   a value, so production's addresses and logins are not printed: whether `worker`'s alert webhook is the rehearsal's
   address or absent (only a release before 0.3.0 reads it), and whether its mail host, login and password are empty. Each must
   be `true`. Anything `false`: stop, correct `.env` by hand and run it again;
   this check is the guard, and it runs once more right before A7's `make up`.
   Then:

   ```bash
   make check-secrets
   ```

   It must print `total: ok 0, failing <n>`, every secret of the dump failing,
   and then fail with `CommandError: <n> secrets open with no configured key`, as
   it should here (a dump with no destination gives `total: ok 0, failing 0` and
   passes); anything above `ok 0` means a key that opens them is still there:
   stop. B2's secrets step fails the same way, after its restore and
   comparison passed. In A7, run the check above once more, in this shell, right
   before `make up`, and skip
   `make resend-owner-invite` and every step that tells someone something: the
   people are production's. In A9, follow `make logs SERVICE=deliveries`: each
   alert to a webhook or Slack shows as `delivery_failed: <id>, cannot_decrypt`, and
   one to a mailbox as `delivery_retry: <id> next at ...` (mail is off) until
   `delivery_failed: <id>, retry_window_ended`; a line `delivery_sent: <id>` means an
   alert left this machine: stop (`make down`) and check `.env`. A release before
   0.3.0 sends from `worker` instead (`make logs SERVICE=worker`): there an alert
   shows as `alert <id> failed after <n> attempts`, and `alert <id> sent` means one
   left.
   Undo: copy `.env` from the secret store again (H1).

## A. The whole database

After a lost disk, a mistaken change across organizations, or a bad migration.

1. **A0. Only after a bad migration: name the code from before it.** On the
   production host, set `PULSE_VERSION=<the release before it>` in `.env`, and
   `unset PULSE_VERSION` if it is exported: A7 then starts that release, whose
   `migrate_all` does not have the migration (README, _Releases_). On a development
   checkout, `git checkout <a commit from before it>`.
   Undo: set `PULSE_VERSION` back in `.env`; `git checkout -`.
2. **A1. `make down`.** Stops Pulse and its `backup` service (and `shop` on the
   development stack), so nothing writes to the database and no new dump removes
   an old one. The data is kept. Undo: `make up`.
3. **A2. `make backup-offsite-fetch FILE=<dump|latest>`.** Only if the disk was
   lost with the dumps: brings that dump, or the newest one, back from the
   off-site copy into the `backups` volume (H3). From a copy made by hand with
   `make backup-export`, `make backup-import FILE=<path of the .dump>` instead.
   Each is refused for a dump of another database, or one already there.
   Undo: nothing to undo; the volume holds one more dump.
4. **A3. `make backups`.** Lists the dumps, oldest first, with their time and size.
   Choose the newest one made before the problem. Undo: nothing changed.
5. **A4. `make restore-check FILE=<dump>`.** Restores the dump into a new
   database, `pulse_restore_check`, prints every organization it holds (its schema,
   slug and public id), then the rows of every table in `public` and in every
   organization's schema next to Pulse's database now, and drops it. Tables that
   differ are marked: rows written or deleted since the dump; after a lost disk
   every one, with `-` on Pulse's side. Then, in a new `api` container with
   `.env`'s keys, it opens every secret the dump holds (`check_secrets`:
   `<public id>: ok <n>, failing <n>` per organization and a total), and drops
   the database whatever that answered. If the restore fails, choose another dump;
   if only secrets fail, put the dump's key in `.env` (_Before you start_) and run
   it again. When the only failing lines are the rows an earlier B8 left at its
   exit (B8, _When `remaining` never reaches 0_; their list is kept with the keys),
   the key is right: those rows fail in every dump made since, and no key opens
   them. Undo: nothing changed.
6. **A5. `make restore FILE=<dump>`.** Renames Pulse's database to
   `pulse_before_restore`, restores the dump into a new database, `pulse_restoring`,
   moves its sequences `ID_GAP` ahead, and only then renames it to `pulse`. Says
   which dump `pulse` is now, then prints the organizations and the rows of every
   table next to `pulse_before_restore`'s,
   then the access the dump gives back: every membership in it that was removed
   from `pulse_before_restore` since the dump (`carol@both.test, owner in acme`).
   Those people can log in and reach those organizations again: once Pulse runs,
   have each removed again (`DELETE /t/<slug>/members/<id>/`). **An account
   deactivated since the dump is active again**, and one with no membership in the
   dump is on no list. List the ones of the database before: `make psql`, then
   `\c pulse_before_restore`, `SELECT email FROM users WHERE NOT is_active;` and
   `\q`. Once Pulse runs, run `make deactivate-user EMAIL=<email> OPERATOR=<your
   name>` for each; for one already deactivated in the dump it says so.
   After a lost disk that database is empty: ask who was deactivated since the
   dump. Refused while `api`, `worker` or `beat` runs or anything is
   connected to Pulse's database, or while a `pulse_before_restore` is left from a
   restore before (the refusal says which of A10 and A5's undo keeps which
   database). If the restore fails or is stopped, the old database is put back; if
   the machine dies halfway, Pulse has no database at all (it does not start) until
   the undo.
   Undo: `make restore-undo` prints what it drops; `make restore-undo CONFIRM=yes`
   drops the restored database, with everything Pulse wrote to it since, and
   renames `pulse_before_restore` back.
7. **A6. `make restore-clear-redis`.** Stops `api`, `worker`, `deliveries`, `scheduler` and `beat` (already
   stopped after A1), then empties the two Redis databases `.env` names: the task
   queue (`CELERY_BROKER_URL`, database 0) and the cache (`PULSE_REDIS_URL`,
   database 1), which holds the cached status pages, the rate limit counters and
   the check locks. It prints each with the keys it removed. Without it, a task
   queued after the dump (a check, an alert's delivery) would run against the
   restored data, and a status page cached after the dump would be served for it.
   It starts Redis (and Postgres) if they are not running, and leaves `api`,
   `worker`, `deliveries`, `scheduler` and `beat` stopped. A release from before backups (in `PULSE_VERSION`
   after A0) has no `flush_redis`: run this step alone with a release that has it,
   `make restore-clear-redis PULSE_VERSION=<that release>`. Redis keeps
   its data in the `redisdata` volume in every stack, development included
   ([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md)): A1 removed its
   container, not the volume, so it still holds all of it here.
   Undo: none, and none needed: what it removes belongs to after the dump. After
   A5's undo, the tasks queued before A1 are gone too: an alert whose delivery was
   queued stays `pending`, since nothing sends pending alerts again yet.
8. **A7. `make up`, then at once `make end-sessions OPERATOR=<your name>`.** On a
   machine that only rehearses this, first run step 4's check of _After a lost
   host_ again: every answer `true`, or stop. `make up` applies the
   migrations the code has and the dump lacks (`migrate_all`: the release's with
   `PULSE_VERSION`, the checkout's without), then starts Pulse and `backup` (the
   release's `pulse-backup` with `PULSE_VERSION`, built from the checkout
   without). `backup` dumps the restored database at once if its
   newest dump is older than an interval, or its last dump failed; if that dump
   fails, `docker compose ps` shows it `unhealthy` 3 minutes later
   (`make logs SERVICE=backup` says why). `make end-sessions` then ends every
   session the dump brought back and prints how many: a session ended since the
   dump, a thief's for instance, would be open again, and a refresh token used
   since would work once more. Everyone logs in again. It runs in the running
   `api`, so it comes after `make up`; until it ends, those sessions work. It writes
   `sessions.ended` to the operator log with your name and your login
   (`make operator-log`). On a release from before the operator log (v0.2.0, in
   `PULSE_VERSION` after A0) it still ends every session, and writes no event: note
   who ran it, and when, with the restore's other notes. A release from before
   sessions has no `end_sessions`: run it as soon as Pulse runs a release that has
   it. Invites come back as the dump had
   them: one revoked since works again until it expires, at most 7 days after it
   was made, so tell each organization's owner to check its pending invites
   (`GET /t/<slug>/invites/`) and revoke any they had revoked. An owner invitation of
   an organization nobody has joined yet is in no owner's list: for each one, run
   `make resend-owner-invite SLUG=<slug> OPERATOR=<your name>` (`make operator-log`
   lists the `owner_invite.issued` events, by slug), so that a token from before
   the dump stops working, and hand the new one over again (with mail on, the
   command mails it to the owner and prints none). With mail on, an invite resent
   since the dump has its earlier token back, which only the invitee's earlier mail
   holds, and an invite the dump has as `queued` has no mail task behind it: the
   owner or an admin resends those (`POST /t/<slug>/invites/<id>/resend/`), which
   ends the earlier token too. For an organization
   with members it answers `<slug> already has members` and changes nothing. API keys come back
   as the dump had them too: one revoked since works again, until it expires or is
   revoked again. Tell each organization's owner to list its keys
   (`GET /t/<slug>/api-keys/`) and revoke again any they had revoked
   (`DELETE /t/<slug>/api-keys/<id>/`, as in B7). The `api_key_revoked` lines that
   would name them went with `api`'s container at A1, unless the host keeps its
   logs elsewhere. Webhook secrets come back too: Pulse signs with the one the dump
   had, a leaked one included, and a receiver that has the newer one refuses. Tell each
   organization's owner to replace again any they had replaced
   (`POST /t/<slug>/destinations/<id>/rotate/`, as in B7). A Slack or webhook URL changed
   since is the old one again, and a destination switched off or deleted since receives
   alerts again: tell them to look through `GET /t/<slug>/destinations/` and do each again
   (B7 has the calls). Passwords come back as the dump had them: one changed since by a
   password reset, often because it was stolen, works again. Tell everyone who reset
   a password since the dump to reset it again (`POST /password-reset`). Second
   factors and recovery codes come back as the dump had them as well: a factor
   removed since works again, so does one moved to a new phone since (the new
   phone's codes are refused), and so do recovery codes replaced or used since. Tell
   everyone who did any of these since the dump to do it again: remove the factor
   (`DELETE /me/mfa`), move it to the new phone (`POST /me/mfa`, then
   `POST /me/mfa/confirm`), or get new codes (`POST /me/mfa/recovery-codes`), each
   after `POST /reauth` with a code of the restored factor or a restored recovery
   code. Someone who removed the factor because the phone was
   lost or stolen has no code for it; an owner or admin cannot remove it either. For
   them, once acksession has checked it is them: `make mfa-reset
   EMAIL=<their email> OPERATOR=<your name>` (README, _Resetting someone's second
   factor_), then they set up a new one. No undo.
   Undo: `make down`, then A5's undo. Ending the sessions has none: people log in
   again.
9. **A8. `make status ORG=<slug>`.** For one organization with a public monitor:
   its status page answers with its monitors, from the restored data.
   Undo: nothing changed.
10. **A9. `make status ORG=<slug>` again, then `make logs SERVICE=deliveries`.** The
    first shows checks running again: a monitor that was `unknown` in A8 is `up` or
    `down` once its next check is done, one interval later at most. When none was
    `unknown`, wait 3 minutes, then `curl -s localhost:8100/ready/pipeline`:
    `{"status":"ok"}` means checks are being made. A healthy check writes no log line; one that is not `up` shows in `make logs SERVICE=worker`
    (`monitor <id> outcome=down error=...`). The second shows alerts
    sent (`delivery_sent: <id>`, one per destination); on a rehearsal machine,
    alerts failing instead (step 4 of _After a lost host_). Ctrl+C stops following.
    Undo: nothing changed.
11. **A10. `make restore-done CONFIRM=yes`.** Drops `pulse_before_restore`
    (without `CONFIRM=yes` it only says so). Only once the restored database is the
    one to keep: after this there is no going back.
    Undo: none.
12. **A11. `make purge-dry-run`, then `make purge`.** A dump taken before a purge
    brings back, as deleted, the organizations, monitors and destinations the
    purge had removed since. The dry run lists each, past its `purge_after` as
    before (`purge`), and changes nothing; `make purge` removes them again now
    instead of at 03:30 UTC (README, _The purge_). An organization purged again
    holds its slug `PULSE_SLUG_REUSE_DAYS` from this purge, not from the first:
    a slug released before the restore is refused at sign-up until then. A slug
    is listed as `release` only when the dump was made after its organization's
    purge and the hold is over. Something deleted after the dump was made comes
    back as it was then, not deleted: its owner deletes it again.
    Undo: the dry run changes nothing; `make purge` has none but this restore, run
    again from A1.

## B. One organization

After an organization's schema was dropped by mistake, with or without its row in
`organizations`. The others keep every change they made since the dump. Rows
deleted by mistake inside a schema that still exists are not brought back this
way: B refuses a schema that exists, and A takes every organization back to the
dump.

1. **B0. `make backup-offsite-fetch FILE=<dump>`.** Only if the dump to restore
   from is off-site only (`make backups-offsite` lists it, `make backups` does
   not): brings it into the `backups` volume, as H3. Undo: nothing to undo; the
   volume holds one more dump.
2. **B1. `make backups`.** Lists the dumps. Choose the newest one made before the
   problem. Undo: nothing changed.
3. **B2. `make restore-check FILE=<dump>`.** As A4. Its first lines give the
   organization's schema, slug and public id in the dump
   (`org_17  acme (0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00)`); its tables are
   `org_17.<table>`, with `-` on Pulse's side while its schema is gone. An
   organization only in Pulse's database is marked `only in pulse`.
   Undo: nothing changed.
4. **B3. `make restore-tenant FILE=<dump> ORG_ID=<public id>`.** Prints the plan and
   changes nothing: the dump and the time it was taken, the organization as the
   dump has it (slug, name, public id, id), the destination database, the schema to
   restore (`org_<id>`), what the shared tables get, and every conflict. When the
   organization's row comes back, the plan lists each membership with its email and
   role, and says which accounts come back with the dump's password, and with their
   second factor when they had one: someone who left or was removed after the dump
   gets access again; one that had already ended when the dump was made is marked
   `ended`, and gives neither access nor the account. A line `second factors` then
   names the key that sealed them, by its key id (`sealed with key 3f9a0c1e`; two ids when the dump was made during a
   key change), and says that each opens only while `PULSE_SECRETS_KEY` or
   `PULSE_SECRETS_KEY_PREVIOUS` is that key; B8 checks it. A
   factor still waiting for its first code does not come back. A conflict refuses the
   restore, and nothing is overwritten:
   - the schema exists in Pulse's database;
   - a row of `organizations` has the organization's id or public id, but is
     another organization;
   - another organization holds its slug now;
   - Pulse's database has purged the organization since the dump (`organization
     <public id> was purged on <date>`): bringing a purged organization back from a
     dump is not supported yet ([ADR 0059](adr/0059-purge.md), _Part 4_);
   - when the organization's row is gone too and comes back: a member's email or
     account id belongs to another account now, or a membership's id to another
     membership.

   It is also refused when the dump holds no organization with that public id, or
   comes from a version of Pulse whose shared tables differ (restore it whole). A
   dump from before second factors has no `mfa_*` tables: it restores, and its
   accounts come back without a factor.
   A refused plan has no way through here: find out with the people concerned
   whether the other organization or account is the one to keep; otherwise A brings
   every organization back to the dump.
   Before B4, `PULSE_SECRETS_KEY_PREVIOUS` in `.env` is blank. If it holds a key, a
   key change is under way: finish it first (README, _The secrets key_, steps 3
   and 4), and start no other until B8 is done or has taken its exit (_When
   `remaining` never reaches 0_, in B8). Left until after B4, it might never
   finish: the secrets B4 brings back under a key `.env` does not hold keep
   `remaining under another key` above 0.

   A key change or an earlier B8 left at that exit is finished when
   `make reencrypt-secrets OPERATOR=<your name>` prints no lock-wait line and its
   `remaining under another key` equals its number of ERROR lines: the key in
   `PULSE_SECRETS_KEY_PREVIOUS` then opens none of the rows still counted, and
   B8's step 1 may replace it. Undo: none needed: that run
   only reseals with the installation's key, as B8's step 3 does.
5. **B4. `make restore-tenant FILE=<dump> ORG_ID=<public id> CONFIRM=yes OPERATOR=<your name>`.**
   Prints the plan again and applies it, in one transaction, while Pulse runs:
   checks the conflicts again, creates the schema, restores it from the dump with
   `pg_restore --schema=org_<id>`, moves its sequences `ID_GAP` ahead, and marks
   the schema with a comment naming this restore, for its undo, and writes
   `organization.restored_from_dump` to the operator log with your name and your
   login (without `OPERATOR`, the login alone). If the
   organization's row is gone too, the row comes back with its public id, its
   memberships, and those of its members' accounts that are missing, all with their
   ids; an account that comes back has its second factor and recovery codes as the
   dump had them (under new ids), but no sessions and no account events, and logs
   in again, with a code when it had a factor. Its pending invites do not come
   back: the owner and admins invite again. An organization deleted when the dump
   was made comes back deleted, with the same `purge_after`; if the account that
   deleted it is in neither the dump nor Pulse's database, who deleted it is left
   empty ([ADR 0061](adr/0061-deleted-organizations.md)). If the row is still
   there, the shared tables are left as they are: a member
   removed since stays removed, and the restored monitors and teams no longer name
   them; a membership deleted along with the schema does not come back. Who invited or
   removed a member is left empty when that account is in neither the dump's members
   nor Pulse's database. Rows already there are never changed: an account that changed its
   password since keeps the new one. Signups wait for its last moments (Pulse's
   clone lock), and answer 503 if that takes longer than
   `PULSE_SIGNUP_LOCK_TIMEOUT_MS` (2 s). Until B5, Pulse checks the organization on
   the dump's tables. If B4 is stopped or fails halfway, nothing is kept.
   Undo: `make restore-tenant-undo ORG_ID=<public id>` prints what it drops;
   with `CONFIRM=yes OPERATOR=<your name>` it writes `organization.restore_undone` to
   the operator log and drops the schema, with everything Pulse wrote to it since
   B4, and deletes the shared rows B4 added (an account's factor and codes go with
   it), nothing else; an account that joined
   another organization since is kept. Refused if the schema or the organization is
   no longer the one B4 restored, or if someone joined the organization since B4.
   Refused too, with nothing changed, while `make migrate` (B5) migrates that
   organization (`<schema> is being migrated`): run it again once that is done;
   and while `public` holds a table of the same name as one of the schema's
   (`public holds <tables>`, as `pulse.E042` at start: DEBUGGING.md).
   A B4 stopped before its end leaves nothing to undo, and the undo says so; if a
   schema of that name has come back since by another way (A), the undo refuses it.
6. **B5. `make migrate`.** Applies the migrations the code has and the dump lacks,
   in that schema too. If it stops with `a lock was not granted`, a dump is being
   written: run it again once `make logs SERVICE=backup` shows `dump ... written`.
   Undo: B4's undo.
7. **B6. `make status ORG=<slug>`.** Its status page answers with its monitors.
   Undo: nothing changed.
8. **B7. Revoke again the API keys revoked since the dump, and do again what was done
   to destinations since.** The schema came back
   with its keys as the dump had them: a key revoked since works again. Each
   revocation wrote one `api_key_revoked` line in `api`'s log, with the key's id in
   `api_key_id`. List those of this organization since the dump, with the dump's
   time from B3's plan in place of `2026-12-02T02:00:00Z` and its public id in
   place of `0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00`. On the production host:

   ```bash
   deploy/release compose logs --no-log-prefix --since 2026-12-02T02:00:00Z api | jq -R -c 'fromjson? | select(.action == "api_key_revoked" and .organization_id == "0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00") | {time, api_key_id, target}'
   ```

   On the development stack, the same with `docker compose` in place of
   `deploy/release compose`:

   ```bash
   docker compose logs --no-log-prefix --since 2026-12-02T02:00:00Z api | jq -R -c 'fromjson? | select(.action == "api_key_revoked" and .organization_id == "0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00") | {time, api_key_id, target}'
   ```

   `--no-log-prefix` leaves each line as Pulse wrote it, `--since` starts at the
   dump, `jq -R 'fromjson?'` skips lines that are not JSON, and the `select` keeps
   this organization's revocations. `api`'s log starts when its container was
   created (`make up` after a release, for one) and keeps its newest 100 MB
   ([OPERATIONS.md, _How long logs are kept_](OPERATIONS.md#how-long-logs-are-kept)):
   a revocation from before is not there. If the first line of
   `deploy/release compose logs --no-log-prefix api | head -n 1` is newer than the
   dump, ask the organization's owner too. Then, as the owner or an
   admin of the organization, with their access token in `TOKEN` (from
   `POST /login`, then `POST /login/mfa` with their code) and the organization's
   slug in place of `acme`, revoke each key again, its `api_key_id` in place of `9`.
   If that person's account came back in B4 and the code from their app answers 503
   "The second factor cannot be checked right now.", their factor is sealed with a
   key this installation does not hold: they log in with one of their recovery codes
   instead, and B8 puts the key back afterwards.

   ```bash
   curl -i -X DELETE http://localhost:8100/t/acme/api-keys/9/ -H "Authorization: Bearer $TOKEN"
   ```

   `-i` prints the status line: `204 No Content`, and the key answers 401 from its
   next request. `GET /t/acme/api-keys/?revoked=true` shows its `revoked_at`.
   Undo: none, and none needed: the key had been revoked before the restore; a
   key revoked by mistake is replaced with a new one.

   Destinations came back in the same way. Pulse signs with the webhook secret the dump
   had, a leaked one included, and a receiver that has the newer one refuses. A URL
   changed since is the old one again, and a destination switched off or deleted since
   receives alerts again. List what was done since the dump, with the same time and
   public id as above. On the production host:

   ```bash
   deploy/release compose logs --no-log-prefix --since 2026-12-02T02:00:00Z api | jq -R -c 'fromjson? | select((.action // "" | IN("destination_rotated", "destination_updated", "destination_deleted", "destination_restored")) and .organization_id == "0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00") | {time, action, destination_id, mode}'
   ```

   On the development stack:

   ```bash
   docker compose logs --no-log-prefix --since 2026-12-02T02:00:00Z api | jq -R -c 'fromjson? | select((.action // "" | IN("destination_rotated", "destination_updated", "destination_deleted", "destination_restored")) and .organization_id == "0b9c6f2e-5d1a-4c3e-9f7b-2a8d4e6c1f00") | {time, action, destination_id, mode}'
   ```

   A destination made after the dump is not in the restored schema: skip it. Do the
   others now, one line at a time, with its `destination_id` in place of `3`.

   `destination_deleted`: delete it again, unless a `destination_restored` line for it
   came later. It answers `204`.

   ```bash
   curl -i -X DELETE "http://localhost:8100/t/acme/destinations/3/?confirm=true" -H "Authorization: Bearer $TOKEN"
   ```

   `destination_updated`: the line does not say what changed. Ask the owner. Until they
   answer, switch it off, so nothing reaches a receiver they may have cut off; it answers
   `200`:

   ```bash
   curl -i -X PATCH http://localhost:8100/t/acme/destinations/3/ -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"status": "inactive"}'
   ```

   Alerts raised while it is off are not sent to it later. Then the owner makes their
   change again (`url`, `to`, `name` or `status`, in the same call), with
   `"status": "active"` if it was on.

   `destination_rotated`: replace its secret again:

   ```bash
   curl -i -X POST http://localhost:8100/t/acme/destinations/3/rotate/ -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"mode": "immediate"}'
   ```

   The last one answers `200` with the new `secret`, shown this once: whoever runs the receiver
   installs it, and what the receiver refuses until then is retried for a while; what ended `failed` by then, send again,
   except an incident's opening whose ending was already sent (`409` `superseded`;
   [README, _Alert destinations_](../README.md#alert-destinations)). A 403 with
   `reauth_required` means the login is more than 5 minutes old: log in again for a new
   `TOKEN`. A 409 on a new `url` or secret can mean that `.env` does not hold the key
   the dump was sealed with: do B8 first. Undo: a destination deleted by mistake is restored
   (`POST /t/acme/destinations/3/restore/`), one switched off is switched on
   (`{"status": "active"}`); the new secret needs none, as the receiver no longer held
   the dump's.
9. **B8. `make check-secrets`.** Only when B3's plan printed a `second factors`
   line. Opens every secret Pulse keeps with `.env`'s keys, the restored second
   factors among them, and changes nothing. `total: ok <n>, failing 0`: every
   restored factor opens, and B is done. A line `public: failing
   accounts.MfaFactor <id> (secret_ciphertext)` names a restored factor no key of this installation
   opens: a code from its owner's app answers 503 "The second factor cannot be
   checked right now." every time, and their recovery codes still log them in (they
   are kept as hashes, not sealed). Undo: nothing changed.

   The plan names the key that sealed them by its key id, the first 8 hex
   characters of the key's SHA-256 ([ADR 0046](adr/0046-destinations.md)); a dump
   made during a key change can name two (`sealed with key 3f9a0c1e, 7b2d9e40`). To
   find which of the keys kept apart from the dumps each one is, on the host, for
   each key:

   ```bash
   python3 -c "import getpass, hashlib; print(hashlib.sha256(getpass.getpass('key: ').encode()).hexdigest()[:8])"
   ```

   `getpass` asks for the key without showing it or keeping it in the shell's
   history, and `hashlib.sha256(...).hexdigest()[:8]` prints its key id, as Pulse
   computes it. On the host, in the checkout, no key change is under way (B3) and
   `.env`'s `PULSE_SECRETS_KEY` stays as it is through every step. Steps 1
   to 3 run once for each key id the plan names, one id after the other, with that
   id's key:

   1. **In `.env`, set `PULSE_SECRETS_KEY_PREVIOUS` to that key.** Undo: set it
      back to what it held before this step.
   2. **`make up`.** Restarts `api`, `worker`, `deliveries`, `scheduler` and `beat`
      with both keys: the factors sealed with that key open, and their owners'
      codes log in. Undo: the undo of step 1, then `make up`.
   3. **`make reencrypt-secrets OPERATOR=<your name>`.** Seals every secret that
      key opens again with `.env`'s own key, the restored factors and the restored
      organization's destinations among them, writes a `secrets.reencrypted` entry
      to the operator log for each batch, and prints `remaining under another key:
      <n>`. Run it again until its output has no line `a lock wait over <n> ms
      ended re-encryption`: a row a lock kept waiting is still under that key. Each
      secret no configured key opens is named in an ERROR line, `no configured key
      opens accounts.MfaFactor <id> (secret_ciphertext) in organization public` or
      `no configured key opens notifications.Destination <id> (<column>) in
      organization <public id>`, and the command fails; while another key id waits its turn, its factors are among
      them. Undo: none needed: every secret it moved now opens with the
      installation's own key, as the rest already did, and its value is unchanged.
   4. **Only when the last id's step 3 printed `remaining under another key: 0`:
      blank `PULSE_SECRETS_KEY_PREVIOUS` in `.env`, then `make up`.** No restored
      secret needs the dump's keys any more. Above 0, stop here and leave
      `PULSE_SECRETS_KEY_PREVIOUS` as it is: each ERROR line of step 3 names a
      secret still under a key `.env` does not hold, and DEBUGGING.md, _A secret
      does not open_, says what each means and what to do; then step 3 again, and
      this step once it prints 0, or the exit below when it never can. Undo: set
      it to the last id's key again, then
      `make up`.
   5. **`make check-secrets`.** Prints `total: ok <n>, failing 0`. Undo: nothing
      changed.

   **When `remaining` never reaches 0.** Rows stay counted for good only for a
   destination of the restored organization that is deleted and whose key nobody
   kept: one already deleted in the dump, or a webhook deleted and created again
   because its key was lost (DEBUGGING.md, _A secret does not open_). Nothing
   removes a deleted destination until the purge reaches destinations
   ([ADR 0059](adr/0059-purge.md), part 2), a known limit
   ([ADR 0056](adr/0056-mfa.md)). A webhook's replaced secret
   (`previous_secret_ciphertext`) under such a key is counted too, until the sweep erases
   it at its end, within 24 hours of the replacement. A dump made during a key change can hold the
   restored organization's destinations under the other key of that time, which
   the plan does not name: the query below names it, and steps 1 to 3 with it
   move them; with no copy of it, they are handled as any destination whose key is
   lost. The secrets commands do not print a row's key id; the database does. On
   the host, in the checkout the stack runs from:

   ```bash
   make psql
   ```

   then, in `psql`, with the restored organization's public id (the first line
   puts the session in its schema; both only read):

   ```sql
   SELECT format('SET search_path TO %I', schema_name) FROM organizations WHERE public_id = '<public id>' \gexec
   SELECT id, type, key_id, previous_key_id, deleted_at FROM destinations WHERE key_id <> '' ORDER BY key_id, id;
   ```

   Each row's `key_id` names the key that sealed it, and `previous_key_id` the one that
   sealed its replaced secret, blank without one: compare both with the plan's
   ids and with the one-liner's for each key kept apart. `deleted_at` is set on a
   deleted one. `\q` leaves `psql`. Undo: nothing changed.

   B is then done once step 5 names no `accounts.MfaFactor` row: each restored
   account logs in with a code from its app, and one whose factor's key nobody
   kept has had `make mfa-reset` (below). Keep step 5's list of failing rows with
   the keys. Skip step 4 and leave `PULSE_SECRETS_KEY_PREVIOUS` as it is. When it
   holds the dump's key, step 3 moved every row that key opens, so it opens none
   of the rows still counted, and Pulse runs with it as with any previous key.
   What that costs, until the purge reaches destinations (it deletes or empties a
   deleted destination after its `purge_after`, and the secrets commands skip an
   emptied one; dumps made before it still hold the rows):
   - `.env` holds the dump's key beside the installation's, so it also opens the
     dumps sealed with that key: keep `.env` as that key is kept;
   - every `make check-secrets` lists those rows as failing, and every
     `make reencrypt-secrets` names them in ERROR lines and fails;
   - every dump made since holds those rows, so `make restore-check` (A4) fails on
     them whatever key `.env` holds: the kept list tells them from a wrong key;
   - a later key change still runs (README, _The secrets key_): its step 1 puts
     the installation's key in `PULSE_SECRETS_KEY_PREVIOUS` in place of the
     dump's, which loses nothing, and its step 3 moves every secret that opens.
     It stops at the same rows and never prints 0, so its step 4 goes by B3's
     test instead: once a step 3 run prints no lock-wait line and its
     `remaining under another key` equals its ERROR lines, the key it replaced
     opens none of those rows; blank `PULSE_SECRETS_KEY_PREVIOUS`, then
     `make up`. After a leak, don't wait: until it is blank, Pulse still opens
     what the leaked key seals. Undo: set it to the replaced key again, then
     `make up`.

   Without any copy of a key, the people whose factors it sealed log in with a
   recovery code. A new factor then takes
   `make mfa-reset EMAIL=<their email> OPERATOR=<your name>`, only once acksession
   has checked it is them (README, _Resetting someone's second factor_). Undo: none;
   the person sets up a new factor.

## To do at handover

- **The timed drill on the operator's own machine and storage.** Once the
  operator has chosen where the off-site copies go (README, _The off-site copy_),
  follow _After a lost host_, then A and B, on a fresh machine with no Pulse on
  it, timing each step, with a production-sized dump and that storage. While
  production runs, that machine is a rehearsal: H1 sets
  `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true` with a login that cannot change the copies
  where the storage has one, A3 to A6 are the proof, and Pulse starts there only
  after step 4's `sed` command and its `docker compose ... config` check answering
  `true` four times, again right before A7's `make up`, and `make check-secrets` showing `ok 0`, without
  `make resend-owner-invite` or any message to the people in the dump. Check that
  alerts fail and none is sent: in A9 `deliveries` logs `delivery_failed: <id>,
  cannot_decrypt` (or, for mail, retries until `retry_window_ended`) for each, never
  `delivery_sent: <id>`, and production's receivers get nothing from that machine. Write the times
  under _Done once_ and in ADR 0052's _Measured restore time_, and compare the
  total with the RTO the operator sets (4 hours proposed).
- **Check the storage's protection with its own tools**: that the server's login
  cannot delete a version on S3-compatible storage with Object Lock, or anything
  on an append-only rest-server. On an SSH server it can: say so in the notes.

## Done once

The date and the results of the last restore of each kind, by following this
page. A restore is tried again when this page or the backup service changes.

### 2026-12-14: A4's secrets step, with a webhook, a Slack and an email destination

On an isolated stack of the checkout (its own Postgres, the backup image built
from `backup/`, the application on the host), with `acme` holding a webhook, a
Slack and an email destination sealed with the stack's key (the endpoints that
create them come in the next change; the rows were written through
`notifications.secrets.seal_credentials`). The steps `make restore-check` runs,
one by one:

- `backup.py dump`, then `backup.py check pulse-20261214T213754Z.dump --keep`:
  `38 tables, 0 differ`, then `pulse_restore_check kept for the next step.`
- `check_secrets` with `POSTGRES_DB=pulse_restore_check` and the stack's key:
  `<acme's public id>: ok 2, failing 0`, `total: ok 2, failing 0`, exit 0. The
  email destination has no secret, so two of three.
- The same with a newly generated key: `failing notifications.Destination 1` and
  `2`, `total: ok 0, failing 2`, and the command failed.
- `backup.py drop-check`: `pulse_restore_check dropped.`; no `pulse_restore_check`
  left in `pg_database`.

The full restore (A) with destinations created through the API is done again once
the endpoints are in, and recorded here.

### 2026-12-14: after a lost host, a rehearsal from the off-site copy, then A and B

At commit 2d6c0c8 of `feat/offsite-backups`: the code of this release, with the
steps as they then were (H2's and step 4's wording was corrected afterwards from
what this run printed, and step 4 later gained `PULSE_WEBHOOK_URL` and
`COMPOSE_PROFILES`), with Docker
29.9.2 and Compose 5.6.1, on a Compose project of its own on the development
machine: `name:` and every published port overridden in an extra file, and the
targets run as
`make DEV="docker compose --profile demo -f compose.yaml -f <its override>" SHOP=: <target>`.
The override joined `backup` to a network with a `restic/rest-server` (0.15.0,
`--append-only`, no login), so the address was `rest:http://<its name>:8000/drill2/`,
with `PULSE_BACKUP_OFFSITE_KEEP_DAYS=0`, and gave `backup` a release host's memory
limit, 128 MiB. Images were already built, so no step includes a build. Data:
`seed_demo` (`acme`, `globex`, 6 accounts) and one webhook destination in `acme`,
its URL and secret sealed with the stack's key; dump
`pulse-20261214T235518Z.dump`, 436 kB. These times are on test data: they prove
the steps, not the RTO (_To do at handover_).

- Production, before: `make backup-offsite-init` (4.3 s), `make up` (34.3 s, healthy
  at once), `make seed`, `make check-secrets` (`total: ok 1, failing 0`),
  `make backup` made and copied the dump (4.7 s; the upload 0.8 s). `backup`'s
  memory peaked at 56 MiB of its 128 MiB.
- The host was lost: `make down`, and the `pgdata`, `backups` and `redisdata`
  volumes deleted.
- H1 as a rehearsal machine: `PULSE_BACKUP_OFFSITE_FETCH_ONLY=true` added to
  `.env.backup`. H2 (1.3 s): the first line `backup.py` printed, after Compose's
  lines, was `off-site fetch only: ...`, then the two copies. H3 `FILE=latest`
  fetched the newer (1.7 s).
- A3 to A6, the rehearsal's proof: A3 listed it (6.0 s, Postgres starting); A4 gave
  50 tables, all differing with `-` on the empty side, and `total: ok 1, failing
  0`: production's key opened the dump's secret (10.5 s); A5 said `Restored: pulse
  is pulse-20261214T235518Z.dump now` (2.5 s); A6 emptied 0 keys in each database
  (2.4 s). About 24 s of commands from H2.
- Step 4's `sed` command as it then was, copied from this file, replaced its six
  lines of `.env` and nothing else (it did not yet move `PULSE_WEBHOOK_URL`: see
  the second run below); `make check-secrets` then printed `total: ok 0, failing 1` and
  failed with `CommandError: 1 secrets open with no configured key` (2.2 s).
- A7 to A10 on that `.env`: `make up` (15.7 s), `make end-sessions` (`Sessions
  ended: 0`, 1.0 s); A8 listed Acme's two public monitors; the worker ran checks,
  mailpit received no message (catcher, the alert receiver, was not read in this
  run), and `make backups-offsite` still listed the same
  two copies: `backup` came back healthy, fetch-only, and uploaded nothing. A10
  dropped `pulse_before_restore` (1.7 s). About 20 s of commands.
- B, from a copy that was off-site only: Acme's schema `org_2` dropped on the
  rehearsal's database (`/t/acme/status` answered 500) and the local dump
  removed. B0 fetched it (1.9 s); B1 listed it (1.4 s); B2 named `org_2  acme
  (<public id>)`, 12 of 50 tables differing, then its secrets step failed as step 4
  says (6.1 s); B3 printed the plan, no conflict (1.9 s); B4 applied it, `added to
  the shared tables: 0 organizations, 0 memberships, 0 accounts` (2.0 s); B5 had
  nothing to apply (1.2 s); B6 listed Acme's two monitors again. About 15 s of
  commands.
- Afterwards `make backups-offsite` still listed two copies: nothing the rehearsal
  did reached the repository.
- A second run, step 4 to A9, after `PULSE_WEBHOOK_URL` joined step 4: at commit
  a939975 of `feat/offsite-backups` (the same code; step 4 as its working tree then
  had it, before `COMPOSE_PROFILES` joined), with the same project and server (dump
  `pulse-20261215T001643Z.dump`, no destinations). As production, before the host
  was lost, an incident's alert reached catcher, which stands for production's
  receiver (`.env.example` points `PULSE_WEBHOOK_URL` there): 1 alert in its inbox.
  Then H1 to A6 as above; step 4's `sed` command, copied from this file, replaced
  its seven lines and nothing else (`PULSE_WEBHOOK_URL=http://127.0.0.1:9/rehearsal`,
  `PULSE_EMAIL_HOST=` among them); `make check-secrets` gave `total: ok 0,
  failing 0` and passed, the dump holding no secret; A7 `make up` (15.6 s). In A9
  the worker logged `alert 1000002 attempt 1 failed (ConnectError('[Errno 111]
  Connection refused'))` up to attempt 4, then `alert 1000002 failed after 5
  attempts`, and no `alert <id> sent` line. catcher's inbox held 0 alerts and
  mailpit 0 messages: nothing reached a receiver.
- Step 4's patterns and its `docker compose ... config` check, added after both
  runs, were tried on copies of `.env.production.example` whose alert webhook,
  mail host, mail login and `COMPOSE_PROFILES=proxy` were written as `NAME=value`,
  `NAME: value` and `NAME = value`, the login with `export ` in front. Compose
  read all three forms: before the `sed` command the check showed `proxy` and
  production's values; after it, with `unset COMPOSE_PROFILES`, no `proxy`, the
  rehearsal's webhook address and the three mail settings `""`. With
  `COMPOSE_PROFILES=proxy` exported in the shell instead, the check showed `proxy`
  again: the `unset` is needed, and the check sees it.
- Its later form, five `true`/`false` answers instead of the values, was tried
  on a copy whose `.env` wrote `PULSE_VERSION: v0.3.0`, the webhook and the
  proxy profile with `:` and the mail host with `export` and ` = `: before the
  `sed` command every answer was `false` and `make -n up` ran no release command;
  after it, with `unset COMPOSE_PROFILES`, every answer was `true`, `.env` held
  `PULSE_VERSION=v0.3.0` and `make -n up` used `compose.release.yaml`; with
  `COMPOSE_PROFILES=proxy` exported, `proxy_absent` was `false`. No value from
  `.env` appeared in its output.
- Without the shipped proxy, gone since: on 2026-12-28 the `sed` command and the check, copied from this file, were
  tried on a copy of `.env.production.example` with `PULSE_VERSION`, the webhook and the mail login written with `:` and
  the mail host with `export` and ` = `. Every one of the four answers was `false` before the command and `true` after
  it, and `.env` held `PULSE_VERSION=v0.3.0`.
- Setting up, from an earlier run the same day: `make up` before `make
  backup-offsite-init` left `backup` unhealthy with `no repository at the
  configured address: make backup-offsite-init`, as README's order (init, then
  `make up`) implies; after the init, `make up` did not recreate `backup` (its
  settings had not changed), so the failure stayed until its next try, and
  `make down`, `make up` cleared it at once.

### 2026-12-02: A and B, as on a host running a release

At the code of `fix(make): FILE, ORG_ID, DIR and CONFIRM reach the shell as one
word each`, on a Compose project of its own, with `PULSE_VERSION` naming a runtime
image built from that commit and tagged as a release on that machine only, and
`STACK` naming that project's files with `compose.release.yaml`:
`make PULSE_VERSION=<tag> STACK="docker compose --env-file <its env> -f compose.yaml -f compose.release.yaml -f <its override>" <target>`.
So the choice of files by `PULSE_VERSION` was not itself used here; `make -n`
showed it, from the environment and from `.env`. Every target printed
`compose.release.yaml`; `api`, `worker` and `beat` ran the release's image;
`shop`'s commands printed `:` and did nothing; `make up` built `backup`, `catcher`
and `flaky` again. The command of `make status` was typed with that project's
port. Data: `acme` with two monitors and their checks, `globex` with none
(`seed_demo`).

- A, after a mistaken change: `make backup` made `pulse-20261202T004632Z.dump`
  (310 kB), then Acme's monitors and checks were deleted. A1 to A10 as written,
  without A0 and A2. A4: 26 tables, 2 differ (`org_2.checks`, `org_2.monitors`).
  A5 said `Restored: pulse is pulse-20261202T004632Z.dump now, pulse_before_restore
  the database before it.`, the same 2 tables differing, and no access given back.
  A6 emptied 0 keys in each database. A7 ran `migrate_all` and
  `up -d --build --wait` on the release's image; `backup` was healthy. A8: Acme's
  two monitors again. A9: checks running, their ids from 1,000,004. A10 first said
  what it would drop, then dropped it.
- B, Acme's schema dropped (`/t/acme/status` answered 500): B3 printed the plan
  (its row in `pulse`, no conflict), B4 restored `org_2`, which carries the comment
  `restored by backup.py, <token>`, B5 ran on the release's image, and B6 listed
  Acme's two monitors. The undo said what it would drop. An `ORG_ID` holding a
  quote and a shell command reached `backup.py` as one word and was refused as not
  a public id; the command did not run. `backup` stayed healthy throughout.

The runs of 2026-11-27 below were done on a Compose project of their own, on
the runtime image, not on the development stack: the same make targets with `DEV`
pointing at that project
(`make DEV="docker compose --env-file <its env> -f compose.yaml -f <its override>" SHOP=: <target>`),
so `shop` was not stopped or started (`SHOP=:` makes its commands do nothing), and
the command of `make status` was typed with that project's port instead of 8100.
Data: `acme`, `globex`, `initech` and `hooli` (schemas `org_2` to `org_5`), five
accounts, six memberships (`carol@both.test` in acme and globex), 40,010 checks.

### 2026-11-27: A, the whole database, after a lost disk

- Before: Pulse stopped, `make backup` made `pulse-20261127T225816Z.dump` (962 kB),
  `make restore-check` on it gave 38 tables, 0 differ, and `make backup-export`
  copied it to a folder outside Docker. Pulse was started again, Globex got a
  monitor "after the dump", Acme's status page was served.
- The disk was lost: Pulse stopped and both volumes, `pgdata` and `backups`,
  deleted.
- A1 to A10 as written. A2 imported the dump; A3 listed it alone; A4 showed every
  table `-` on Pulse's side. A5 restored all 38 tables with exactly the dump's row
  counts, table by table (`public.users` 5, `public.memberships` 6,
  `public.organizations` 5, `org_3.checks` 40,010), and said there were no
  memberships before it to compare with. A6 emptied databases 0 and 1 (0 keys:
  A1 had removed the Redis container). A7 had no migration to apply and made no
  dump, the imported one being less than a day old. A10 first said what it would
  drop, then dropped `pulse_before_restore` with `CONFIRM=yes`.
- After A7: four seeded owners logged in (200 each); `carol@both.test` listed
  acme and globex; every public id was the dump's (acme `15a55178-...`, globex
  `cd45326d-...`). Globex had 10 monitors, without "after the dump". A monitor on a
  failing target opened an incident, and the catcher received `incident.opened`
  from acme with `alert_id` 1,000,003, past the gap.

### 2026-11-27: B, Acme alone, after its schema was dropped

On the same project, Pulse running.

- `make backup` made `pulse-20261127T230412Z.dump`. Then Globex got a monitor
  "after the second dump", and Acme's schema was dropped with
  `DROP SCHEMA org_2 CASCADE`. `/t/acme/status` answered 500.
- B1 to B6 as written, with `ORG_ID=15a55178-3139-46d8-9527-6a56b485a388`. B2 listed
  `org_2  acme (15a55178-...)` and its tables `-` on Pulse's side. B3 printed the
  plan (the dump and its time, acme as the dump has it, id 2, the database `pulse`,
  the schema `org_2`, its row still in `pulse`, no conflict) and changed nothing.
  B4 printed it again and restored `org_2`, adding no shared row. B5 had nothing to
  apply. B6: Acme's status page answered with its monitors again.
- Globex kept "after the second dump": 11 monitors against the dump's 10.
- Refused, nothing changed: Globex, whose schema exists (`the schema org_3 exists in
  pulse`); `ORG_ID=acme` (not a public id); `CONFIRM=y`; a public id the dump does
  not hold; and Initech, deleted whole and its slug signed up again by someone else
  since (`the slug initech is organization b5485942-...'s now, id 1000006`).
- Hooli deleted whole (its membership, its account, its row, its schema): the plan
  listed its membership and the account coming back with the dump's password; B4
  added 1 organization, 1 membership and 1 account with their ids, and its owner
  logged in again. The undo first said what it would drop, then with `CONFIRM=yes`
  removed exactly those and the schema; B4 again brought them back.

### 2026-11-27: during a dump

With a dump held on its output (its 222 locks taken): `make migrate` with a
migration to apply failed after 6.2 s with `Migrating org_3, globex (<public id>),
failed; ... a lock was not granted within 5000 ms`, and applied once the dump was
done. A signup took 0.24 s (201), and its organization was in the next dump. The
hourly roll-up ran to the end in 0.84 s. On a 200 kB disk a dump failed with
`No space left on device`, its partial file was removed, and the earlier dump
stayed; with a wrong password it failed with `password authentication failed`,
and the earlier dump stayed.
