# Operating Pulse

The operator's work on a running host: the `make` targets, a new customer
organization, letting someone back in, mail, what Pulse keeps and for how long,
what it records, and its logs. Every command is typed on the host, in the
checkout Pulse runs from, unless a step says otherwise. Installing, upgrading and
the TLS proxy: [DEPLOY.md](DEPLOY.md); every setting: [CONFIGURATION.md](CONFIGURATION.md).

## Shortcuts

With `PULSE_VERSION` set, exported or in `.env`, as on a host that runs a release
([DEPLOY.md, _Running one_](DEPLOY.md#running-one)), every target that drives Pulse's stack runs
`deploy/release compose` instead: `docker compose -f compose.yaml -f
compose.release.yaml` on the release's images by the digests the release published,
checked first and recorded (`make verify-release`; [DEPLOY.md, _Running one_](DEPLOY.md#running-one),
step 3). It leaves `shop` alone: `make up`, `down`, `migrate`, `deploy-check`,
`deployed`, `preflight`, `releases`, `logs`, `end-sessions`, `reencrypt-secrets`,
`check-secrets`, `operator-log`, `recovery-proof`, `recovery-proof-end`,
`mfa-reset`, `deactivate-user`, `create-organization`, `resend-owner-invite`,
`drop-unclaimed-organization`, `send-test-email`, `purge`, `purge-dry-run`,
`restore-organization`, `hold-slug`, `slug-holds`, `without-destination`, and the backup, off-site copy and restore targets. The
development targets (`seed`, `test`, `openapi`, `release-check`, `psql`,
`explain`, `rollup`, the load test's and the demo's) keep development's files; on a
release host `demo-break` and `demo-fix` do nothing, since there is no `shop`, and
`migrate-orgs-back` refuses.

The development targets (`seed`, `test`, `openapi`, `psql`, the demo's and the load
test's, and the others named above): [DEVELOPMENT.md,
_Shortcuts_](DEVELOPMENT.md#shortcuts).

| Shortcut | What it does |
| --- | --- |
| `make up` | Creates the `pulse-targets` network if it is missing, applies migrations, then builds and starts Pulse and `shop`, and waits up to 180 s for every service to be healthy. In development it starts `catcher`, `flaky` and `mailpit` too (profile `demo`). Needs `.env` ([README, _Quick start_](../README.md#quick-start), steps 2 and 3) |
| `make down` | Stops Pulse and `shop`. Database and Redis data are kept |
| `make verify-release` | On a release host, before an upgrade or a rollback: reads the release's `release-images.txt` from the repository the checkout was cloned from, pulls `pulse` and `pulse-backup` by those digests, checks that the registry's tags name the same images, and records them in `.release-images` for every later target to run by digest. It prints one `verified` line per image, or exits 1 ending `not upgrading; nothing was started or migrated` ([DEPLOY.md, _Running one_](DEPLOY.md#running-one), step 3). Starts nothing |
| `make deploy-check` | On a production host, after editing `.env` and before `make up`: first refuses an `.env` or `.env.backup` other accounts can read or change (`.env has mode 644, so other accounts can read or change it: chmod 600 .env`), before any Docker command; then Django's deployment checklist (`manage.py check --deploy --fail-level WARNING`) in a new `api` container. It prints `System check identified no issues (2 silenced).` when `.env` is fit for production. On a development `.env` it fails (`DEBUG` is on). Reads only |
| `make deployed` | For `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup`: the image each container runs and that image's digest in the registry, read with `docker inspect`: on a release host, the digests `make verify-release` recorded ([DEPLOY.md, _Running one_](DEPLOY.md#running-one), step 7). An image built on the host has no digest and says so; a service with no container says `not running`. Reads only |
| `make migrate` | `manage.py migrate_all` in the running `api` container: first the checks of `make preflight`, in every organization, and nothing migrated while one refuses; then the shared schema `public`, then the template schema new organizations are copied from, then every organization, oldest first. It stops at the first schema that fails and names it |
| `make preflight` | `manage.py migrate_all --preflight` in a new `api` container, of the code checked out (or, with `PULSE_VERSION` set, of that release's image): lists every monitor of every organization that one of its migrations would refuse, by organization slug and monitor id, and migrates nothing. It prints `Nothing to refuse in <n> organizations.` when there is none, and ends with `this version needs a planned stop` when a migration of it cannot run under the version before ([DEPLOY.md, _A planned stop_](DEPLOY.md#a-planned-stop)). Run it before starting new code ([DEPLOY.md, _Running one_](DEPLOY.md#running-one)); `migrate_all` runs the same first and migrates nothing while one is listed ([README, _Troubleshooting_](../README.md#troubleshooting)) |
| `make releases` | `manage.py schema_releases` in a new `api` container: one line per schema (`public`, the template, every organization) with the release whose `migrate_all` last finished it and its state, `ready` or `migrating` (a run that is going on, or that stopped there). It changes nothing, and ends with an error naming how many are not `ready` at the release that runs ([DEPLOY.md, _Running one_](DEPLOY.md#running-one)) |
| `make end-sessions OPERATOR=<your name>` | `manage.py end_sessions` in the running `api` container: ends every open session and prints how many. Everyone logs in again; there is no undo. It writes `sessions.ended` to the operator log with your name (without `OPERATOR`, your login) and your login (_What is recorded_). When to run it: [SECURITY.md](../SECURITY.md), _8. Using a stolen token_, and after a full restore ([RESTORE.md](RESTORE.md), A7). Run twice, the second ends nothing |
| `make reencrypt-secrets OPERATOR=<your name>` | `manage.py reencrypt_secrets` in a new `api` container: after a key change, seals every secret again with `PULSE_SECRETS_KEY` ([CONFIGURATION.md, _The secrets key_](CONFIGURATION.md#the-secrets-key)). Safe to run again |
| `make check-secrets` | `manage.py check_secrets` in a new `api` container: opens every secret with the configured keys and prints `public: ok <n>, failing <n>`, the same line per organization (by public id), then `total: ok <n>, failing <n>`; fails when one does not open. Reads only |
| `make operator-log` | `manage.py operator_log` in the running `api` container: prints the operator log, oldest first, one event a line: the time (UTC), the action, the organization's slug (or `-`), `actor=` and `ran_by=`, the request id and what changed as JSON. `ORG=<slug>` keeps one organization's, a deleted one's too; `SINCE=<YYYY-MM-DD>` those from that day on: `make operator-log ORG=acme SINCE=2026-12-01`. Reads only |
| `make create-organization SLUG=<slug> NAME=<name> OWNER=<email> OPERATOR=<your name>` | `manage.py create_organization` in the running `api` container: creates a customer organization with no member and an invitation for its first owner, valid 7 days, and prints its public id, then the invitation's token, shown once, alone on the last line; when Pulse sends mail, it mails the invitation to the owner instead and prints no token (_Onboarding a customer organization_). `SLUG`, `NAME` and `OWNER` count only when typed on the command line. Writes `organization.created` and `owner_invite.issued` to the operator log. **Undo, until someone joins: `make drop-unclaimed-organization SLUG=<slug> CONFIRM=yes OPERATOR=<your name>`** |
| `make resend-owner-invite SLUG=<slug> OPERATOR=<your name>` | `manage.py resend_owner_invite`: for an organization nobody has joined yet, ends its owner invitation, expired or not, and prints a new one for the same email (mails it, when Pulse sends mail). Refused once someone joined: the owner invites people then. No undo needed: the old token already works no more |
| `make drop-unclaimed-organization SLUG=<slug> OPERATOR=<your name>` | `manage.py drop_unclaimed_organization`: says what dropping an organization nobody ever joined removes (its schema, its invitations, its row), and changes nothing. With `CONFIRM=yes`, drops it, writes `organization.dropped_unclaimed` to the operator log, and says to wait 5 minutes before creating the slug again. Refused for an organization anyone has joined; refused, changing nothing, while `make migrate` migrates it (run it again). **Undo: `make create-organization` again; a new token goes to the owner** |
| `make recovery-proof EMAIL=<email> OPERATOR=<your name>` | `manage.py issue_recovery_proof` in the running `api` container: for someone kept out by wrong passwords on their email, once you have checked it is them, prints a proof that lets one login with their password past the email's count, within 15 minutes, for at most 3 passwords (_Letting someone in during a password flood_). It ends their earlier proof, and writes `recovery.issued` to the operator log (`recovery-proof-end`: `recovery.ended`, when it ended one). `EMAIL` and `OPERATOR` count only when typed on the command line. **Undo: `make recovery-proof-end EMAIL=<email> OPERATOR=<your name>`** |
| `make recovery-proof-end EMAIL=<email> OPERATOR=<your name>` | Ends the live recovery proof of that account and prints how many it ended (0 or 1). Run twice, the second ends nothing. **No undo: an ended proof stays ended; issue a new one with `make recovery-proof EMAIL=<email> OPERATOR=<your name>`** |
| `make mfa-reset EMAIL=<email> OPERATOR=<your name>` | `manage.py reset_mfa` in the running `api` container: for someone who lost their second factor and its recovery codes, once acksession has checked it is them, deletes the factor and the codes, ends every session of the account, writes `mfa.reset` to the operator log and `mfa_reset_by_operator` to their activity, and mails them; prints `Second factor reset for <email>; sessions ended: <n>` (_Resetting someone's second factor_). Refused, changing nothing, for an unknown email and for an account with no factor. `EMAIL` and `OPERATOR` count only when typed on the command line. **No undo: the person sets up a new factor** |
| `make deactivate-user EMAIL=<email> OPERATOR=<your name>` | `manage.py deactivate_user` in the running `api` container: for someone whose access must end everywhere, once acksession has checked the request. Closes the account (nobody logs in to it, and its password is erased), ends its sessions, deletes its pending password reset and writes `user.deactivated` to the operator log, in one transaction; then ends its membership in each organization as a removal does, each in its own. Prints `Deactivated <email>; sessions ended: <n>`, then `Left: <slug> (<public id>), ...` or `Left: no organization`. Stopped partway, run it again: it prints `<email> was already deactivated` and ends what is left. Refused, changing nothing, for an unknown email, and while the account owns an organization that is not deleted, naming each: ownership is transferred first (`POST /t/<slug>/ownership/`). **The API keys the person made keep working**: a key belongs to its organization. Tell the owner of each organization in `Left:` to look for that email as `created_by` in `GET /t/<slug>/api-keys/` and to end each key with `DELETE /t/<slug>/api-keys/<id>/`. It also ends the membership of the owner of a deleted organization, which can then not be restored. `EMAIL` and `OPERATOR` count only when typed on the command line. **No undo: the person needs a new account, with another email** |
| `make send-test-email TO=<address>` | `manage.py send_test_email --to <address>` in the running `api` container: sends one message, `[Pulse] test`, through the relay `PULSE_EMAIL_*` name, now, and prints `relay answered <code> <text>` and its `Message-ID`; on a refusal, or a relay it cannot reach or secure, it ends naming it (_Sending mail_). `TO` counts only when typed on the command line. Records nothing and is outside the mail limits. No undo: the message is sent |
| `make logs SERVICE={api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Follows one service's log. Without `SERVICE`, `api` |
| `make purge-dry-run` | `manage.py purge_dry_run` in the running `worker` container: one line per organization, monitor or destination past its `purge_after` and per slug past its hold, what the purge would do and the rows it would remove or strip. Reads only, takes no lock (_The purge_) |
| `make purge` | `manage.py purge` in the running `worker` container: purges now what is past its `purge_after` and releases the slugs past their hold, as the night's run does, and prints the summary. No undo: restore from a backup ([RESTORE.md](RESTORE.md)). Run twice, the second purges nothing more |
| `make restore-organization ORG_ID=<public id> REASON="<why>" OPERATOR=<your name>` | `manage.py restore_organization` in the running `api` container: says what restoring a deleted organization brings back and the time it was deleted at, and changes nothing. With `DELETED_AT=<that time> CONFIRM=yes`, restores it as its owner's restore does and writes `organization.restored` to the operator log; a refusal changes nothing and writes `organization.restore_refused` (_Restoring an organization its owner cannot_). `REASON` and `DELETED_AT` count only when typed on the command line. **No undo by an operator: only its owner can delete it again, if they can log in** |
| `make hold-slug SLUG=<slug> REASON="<why>" OPERATOR=<your name>` | `manage.py hold_slug` in the running `api` container: holds the slug for ever on the organization that has it, whatever its state, so that no one else gets it after its purge, and writes `slug.held` to the operator log ([README, _Deleting and restoring an organization_](../README.md#deleting-and-restoring-an-organization)). `SLUG` and `REASON` count only when typed on the command line. Refused, changing nothing, for a malformed or reserved slug and for one no organization has. **No undo: lifting a hold is not built** |
| `make slug-holds` | `manage.py slug_holds` in the running `api` container: one line per slug held and not released, with its public id, its organization's state (`active`, `deleted`, `purged`) and `for ever` or until when. Reads only |
| `make without-destination` | `manage.py without_destination` in the running `api` container: one line per organization with no active destination, whose alerts reach nobody: its slug, its public id, and `no destination` or how many are inactive; then `<n> of <n> organizations have no active destination`. Deleted organizations are left out; no destination's name, URL or address is shown. One that `could not be read` is named and counted, and the target then fails: its list is incomplete, and the ERROR line `without_destination failed` says why. What to do: ask the organization's owner or an admin to make one ([README, _Alert destinations_](../README.md#alert-destinations)). Run it after the upgrade from v0.2.0 and after onboarding an organization. Reads only |
| `make backup` | One dump of the whole database now, into the `backups` volume ([README, _Backups_](../README.md#backups)) |
| `make backups` | Lists the dumps, oldest first, with their time and size |
| `make backup-export DIR=<folder>` | Copies the dumps the folder lacks into it, each mode 0600 and owned by the folder's owner: the folder a copy elsewhere is made from |
| `make backup-offsite-init` | Makes the off-site repository named in `.env.backup`, once ([README, _The off-site copy_](../README.md#the-off-site-copy)) |
| `make backups-offsite` | Lists the dumps off-site, oldest first, with their time and size |
| `make backup-offsite-fetch FILE={<dump>\|latest}` | Brings one dump back from off-site into the `backups` volume ([RESTORE.md](RESTORE.md)) |
| `make backup-offsite-check` | Checks the off-site repository's structure, as each copy does ([DEBUGGING.md](../DEBUGGING.md)) |
| `make backup-offsite-unlock` | Removes the off-site locks a stopped `restic` left ([DEBUGGING.md](../DEBUGGING.md)) |
| `make backup-import FILE=<path of a .dump>` | Copies one dump of this database from elsewhere into the `backups` volume, after a lost disk ([RESTORE.md](RESTORE.md), A2) |
| `make restore-check FILE=<dump>` | Restores a dump into a new database, `pulse_restore_check`, prints every organization in it (schema, slug and public id) and the rows of every table next to Pulse's, then opens every secret it holds with `.env`'s `PULSE_SECRETS_KEY` in a new `api` container (`manage.py check_secrets`: `public: ok <n>, failing <n>`, the same line per organization (by public id), then `total: ok <n>, failing <n>`), and drops it again whatever that step answered. Fails when a secret does not open. Pulse is not touched |
| `make restore FILE=<dump>`, `make restore-undo`, `make restore-done` | The whole database from a dump, with Pulse stopped: [RESTORE.md](RESTORE.md), A. The undo and the drop of the old database say what they would do, and do it with `CONFIRM=yes`. **Undo: `make restore-undo CONFIRM=yes`** until `make restore-done CONFIRM=yes` |
| `make restore-clear-redis` | After `make restore`, before `make up`: stops `api`, `worker`, `deliveries`, `scheduler` and `beat` and empties the Redis databases of `CELERY_BROKER_URL` and `PULSE_REDIS_URL` (0 and 1: the task queue, the cache and the locks), so nothing from after the dump reaches the restored data ([RESTORE.md](RESTORE.md), A6) |
| `make restore-tenant FILE=<dump> ORG_ID=<public id>` | Prints the plan for restoring one organization whose schema is gone into the running database, its conflicts included, and changes nothing. With `CONFIRM=yes`, applies it: [RESTORE.md](RESTORE.md), B. Applied, it and its undo each write an event to the operator log with `OPERATOR=<your name>` (without it, your login). **Undo: `make restore-tenant-undo ORG_ID=<public id> CONFIRM=yes`** |

## Onboarding a customer organization

The operator creates each customer's organization and invites its first owner, who
sets their own password; the owner then invites everyone else ([README, _People_](../README.md#people-invites-the-member-list-roles-and-ownership)). Each step
is typed on the host, in the checkout Pulse runs from, except the 4th, which the
owner does ([ADR 0049](adr/0049-closed-signup-and-operator-created-organizations.md)).

1. Create it, with the slug the customer will see in every URL (it never changes),
   its name, and the owner's email:
   `make create-organization SLUG=globex NAME="Globex" OWNER=carol@globex.test OPERATOR="Ops Dan"`.
   `SLUG`, `NAME` and `OWNER` are the organization's; `OPERATOR` names you in the
   operator log (without it, your login). It prints
   `Organization globex created, public id <uuid>.`, then
   `Owner invitation for carol@globex.test, valid until <YYYY-MM-DD HH:MM> UTC, shown once:`
   and the token on the last line: copy it now, Pulse keeps only its hash. When
   Pulse sends mail (`PULSE_EMAIL_HOST`, [CONFIGURATION.md](CONFIGURATION.md)), the second line ends
   `sent by mail.` instead and no token is printed: the owner gets the link by
   mail, and step 3 has nothing to hand over.
   **Undo: `make drop-unclaimed-organization SLUG=globex CONFIRM=yes OPERATOR="Ops Dan"`.**
2. Limits and access to private targets, before handing it over: not yet (tickets
   58 and 54). Nothing to type.
3. Hand the token to the owner through a channel you knew before (the customer's
   contact on file), never by posting it where others read. It works once, for 7
   days, and only for an account with that email. Changes nothing in Pulse.
4. The owner joins, with their own password, on your installation's address
   (`https://pulse.example.com` below; `http://localhost:8100` in development).
   First they put the token you handed over into `INVITE_TOKEN`, in their own
   shell:

   ```bash
   INVITE_TOKEN='<the token from step 1>'
   ```

   Without an account they sign up with it (no organization is created for them):

   ```bash
   curl -s -X POST https://pulse.example.com/signup -H 'Content-Type: application/json' \
     -d "{\"email\": \"carol@globex.test\", \"password\": \"their own long passphrase\", \"invite_token\": \"$INVITE_TOKEN\"}" | python3 -m json.tool
   ```

   It answers 201 with `globex` and the role `owner`. A 409 `An account with this
   email already exists.` means they have one: they log in, which puts their
   access token into `THEIR_TOKEN`, and accept:

   ```bash
   THEIR_TOKEN=$(curl -s -X POST https://pulse.example.com/login -H 'Content-Type: application/json' \
     -d '{"email": "carol@globex.test", "password": "their own long passphrase"}' | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   curl -s -X POST https://pulse.example.com/invites/accept -H "Authorization: Bearer $THEIR_TOKEN" \
     -H 'Content-Type: application/json' -d "{\"token\": \"$INVITE_TOKEN\"}" | python3 -m json.tool
   ```

   The first line logs in and keeps the access token; the second accepts the
   invitation and answers 201 with `globex` and the role `owner`.
   Then they invite their colleagues ([README, _People_](../README.md#people-invites-the-member-list-roles-and-ownership)). No undo: the owner is the owner.
5. Check it: `make operator-log ORG=globex` lists `organization.created` and
   `owner_invite.issued` with your name. Reads only.

A token lost or expired before the owner joined:
`make resend-owner-invite SLUG=globex OPERATOR="Ops Dan"` prints a new one, and the
old one stops working; hand over the new one (step 3). No undo needed.
An organization nobody will join (the deal fell through, a typo in the slug):
`make drop-unclaimed-organization SLUG=globex OPERATOR="Ops Dan"` says what it would
drop; add `CONFIRM=yes` to drop it. Wait 5 minutes before creating the same slug
again: each API process remembers a slug's organization that long. Once someone
joined, both are refused.

## Letting someone in during a password flood

While someone sends 10 wrong passwords a minute for an email, every login for it
answers 429, the right password too, until the minute after they stop. A person
with an open session keeps working; one with none left (a new laptop) cannot get
in. A new password does not help, and neither does emptying the counter: the next
login meets the count again. The operator, the person who runs Pulse's host, can
issue a recovery proof that lets one login, with the person's password, skip the
email's count ([ADR 0016](adr/0016-rate-limiting.md), amended 2026-12-10).
Every step but the 5th is the operator's, typed on the host, in the checkout Pulse
runs from.

1. Confirm the flood: `make logs SERVICE=api` follows the api's log. A flood is
   many `"path": "/login", "status": 401` lines a minute, then `"status": 429` on
   `/login`, which goes on while the person reports that the right password gets
   `Request was throttled`. Ctrl+C stops following. Changes nothing.
2. Check it is the person, through a channel you knew before they asked (the
   company chat account or the phone number on file), never the one the request
   came from: whoever asks may be the one sending the wrong passwords. Changes
   nothing.
3. Issue the proof, with the email and your own name:
   `make recovery-proof EMAIL=bob@acme.example OPERATOR=carol`. It prints
   `Recovery proof for bob@acme.example, valid until <date> <time> UTC, for one
   login and at most 3 passwords:` and the proof, 43 characters, on the next line,
   once; then its log line `recovery proof issued` with `operator` and `ran_by`
   (your host login). An unknown email, or an account nobody can log in to, prints
   `No account that can log in has this email.` and issues nothing. A second run
   ends the first proof. **Undo: `make recovery-proof-end
   EMAIL=bob@acme.example OPERATOR=carol`**, which prints `Recovery proofs ended:
   1`.
4. Hand the proof over as text, through the channel of step 2. Never read it
   aloud, and never send it through the channel the request came from.
5. The person, on their own device, sends it with their email and password to
   Pulse's address, within 15 minutes (`<Pulse's address>` is the one they log in
   to; in development, `localhost:8100`):

   ```bash
   curl -s "<Pulse's address>/login" -H 'Content-Type: application/json' \
     -d '{"email": "bob@acme.example", "password": "<their password>", "recovery_proof": "<the proof>"}'
   ```

   It answers the tokens of an ordinary login. A wrong password answers 401 and
   uses one of the proof's 3 attempts. Once in, they check `GET /me/activity` and
   `GET /me/sessions`, and `POST /logout/all` if they see a session they do not
   know ([README, _API_, _Sessions_](../README.md#api)).
6. Confirm it was used: `make logs SERVICE=api` shows `recovery proof used` with
   the person's `user_id` and the new `session_id`, and their activity shows
   `recovery_login`. Changes nothing.
7. If it was issued by mistake, or not used: `make recovery-proof-end
   EMAIL=bob@acme.example OPERATOR=carol`, or let its 15 minutes run out. **No
   undo: an ended proof stays ended; issue a new one with `make recovery-proof
   EMAIL=bob@acme.example OPERATOR=carol`** (step 3).

Where each record lives: the proof's row in `recovery_proofs` keeps `issued_by`
(your `OPERATOR`), `ran_by` and `created_at`, until 30 days after its 15 minutes
run out, used, ended or not (_Data retention_); the person's activity keeps `recovery_issued` and
`recovery_login` for 90 days; the operator log keeps `recovery.issued` and, when
one was ended, `recovery.ended`, with your `OPERATOR` and `ran_by` (_What is
recorded_); the api log has `recovery proof used`. The line
`recovery proof issued` is printed in your terminal only: a command run with
`docker compose exec` does not write to the api container's log. No record holds
the proof, which is stored only as its sha256.

## Resetting someone's second factor

Someone who lost both the phone with their authenticator app and their recovery
codes cannot log in, and an owner or admin cannot remove the factor themselves.
Only the operator, the person who runs Pulse's host, can reset it
([ADR 0056](adr/0056-mfa.md)). The reset is what someone holding only the
stolen password would ask for, so it waits for acksession's identity check. Every
step but the 1st and the 4th is the operator's, typed on the host, in the checkout
Pulse runs from.

1. acksession checks it is the person, through a channel known before they asked
   (the company chat account or the phone number on file), never the one the
   request came from, and tells the operator the account's email. Changes nothing.
2. Reset it, with the email and your own name:
   `make mfa-reset EMAIL=bob@acme.example OPERATOR=carol`. It prints
   `Second factor reset for bob@acme.example; sessions ended: <n>`, then its log
   line `second factor reset` with `operator`, `ran_by` (your host login) and
   `sessions_ended`. An unknown email, or an account nobody can log in to, prints
   `No account that can log in has this email.`; an account without a factor
   prints `This account has no second factor.`; both change nothing. **No undo:
   the factor and its recovery codes are deleted; the person sets up a new one**
   (step 4).
3. Confirm it: `make operator-log SINCE=<today, YYYY-MM-DD>` prints a line with
   `mfa.reset`, `actor=carol`, `ran_by=<your login>` and
   `{"sessions_ended":<n>,"user_id":<their id>}`. Changes nothing.
4. The person logs in with their password alone, then sets up a new factor at once
   (`POST /me/mfa`, then `POST /me/mfa/confirm`, [README, _API_, _A second factor_](../README.md#api)): as an owner
   or admin, every change is refused until they do. When Pulse sends mail, they
   also get `[Pulse] The second factor of your account was reset`; if they did not
   ask for it, they tell acksession, and their password is changed too
   (`POST /password-reset`).

Where each record lives: the operator log keeps `mfa.reset` with your `OPERATOR`
and login; the person's activity keeps `mfa_reset_by_operator` for 90 days
(_Data retention_). No record holds the factor's secret or a recovery code.

## Restoring an organization its owner cannot

Until its `purge_after`, a deleted organization is restored by its owner, through the
API ([README, _Deleting and restoring an organization_](../README.md#deleting-and-restoring-an-organization)).
When the owner cannot (they left the customer, or lost their account), the operator
does it here ([ADR 0061](adr/0061-deleted-organizations.md), amended 2026-12-26). Pulse
does not check who asks: acksession does, before step 1. Not during a release roll.

**Ask first whether the owner meant the deletion, and whether they can still log in.**
The restore gives the organization back to that owner, whoever asked for it. One who
can log in may do all an owner may: read everything, delete it again, transfer it. No
command takes ownership from them: `make deactivate-user` is refused while they own it,
and run before the restore it leaves an organization nobody can restore. So, when they
left the customer but can log in:

- they agree: right after the restore they log in and hand it to an admin the customer
  names (`POST /t/<slug>/ownership/`; [README, _People_](../README.md#people-invites-the-member-list-roles-and-ownership)).
  **They are then an admin, still with access**: the new owner removes them
  (`DELETE /t/<slug>/members/<id>/`, `<id>` from `GET /t/<slug>/members/`).
  **API keys they made or were given keep working** after it, until revoked or expired:
  the new owner lists the keys (`GET /t/<slug>/api-keys/`), finds theirs by `created_by`,
  asks who holds the others, since Pulse does not know, and revokes theirs and any the
  former owner holds (`DELETE /t/<slug>/api-keys/<id>/`; a revoked key cannot be brought
  back, so a script that uses one needs a new key first);
- they do not, or do not answer: tell the customer, before step 3, that the restore does
  not keep that person out. Each new deletion starts a new grace period, so what is
  deleted again can be restored again.

1. Print the plan, with the organization's public id (the `organization_id` of API
   answers, payloads and logs; [DEBUGGING.md, _An organization's checks and alerts stopped_](../DEBUGGING.md#an-organizations-checks-and-alerts-stopped)
   lists the deleted ones) and why. Changes nothing, records nothing.

   ```bash
   make restore-organization ORG_ID=6b366f07-b0bc-4f00-8ba2-c173898ba664 REASON="support request 4711" OPERATOR="Ops Carol"
   ```

   ```text
   Would restore acme (6b366f07-b0bc-4f00-8ba2-c173898ba664) "Acme", owner "alice@example.com", 1 member.
   Deleted (deleted): deleted_at=2026-12-26T11:02:40.091551+00:00
   Restorable until 2027-01-25T11:02:40.091551+00:00.
   0 deliveries still waiting would be skipped, never sent.
   Nothing changed. To restore it, run this again with that deleted_at as DELETED_AT and CONFIRM=yes.
   ```

2. Check the slug, the name, the owner and the time of the deletion against the
   request. The plan reserves nothing: `purge_after` keeps running. **It is the last
   check before a step an operator cannot undo.**
3. Restore it: the same command with the plan's `deleted_at`, in full. **No undo by an
   operator.** Only its owner deletes it again, logged in, with their password and
   second factor (`DELETE /t/<slug>/`), which starts a new grace period; when they
   cannot log in, it stays.

   ```bash
   make restore-organization ORG_ID=6b366f07-b0bc-4f00-8ba2-c173898ba664 REASON="support request 4711" OPERATOR="Ops Carol" DELETED_AT=2026-12-26T11:02:40.091551+00:00 CONFIRM=yes
   ```

   It ends with `Restored acme (6b366f07-b0bc-4f00-8ba2-c173898ba664): 0 deliveries
   skipped. Run 8c8e54e4-1b78-4641-b1fb-46a3419d790c.` Members, roles, teams, monitors,
   history, destinations and keys are as they were, and checks resume at the next
   tick. Run twice, the second says `is not deleted: nothing changed.` and succeeds.
4. Confirm it: `make operator-log ORG=acme` prints `organization.restored` with your
   name, your login, the reason and the run's id. Changes nothing. Pulse mails nobody:
   tell the customer.

`DELETED_AT` names one deletion. If the owner restored the organization and deleted it
again since the plan, the command refuses instead of undoing the later deletion. What
each refusal means: [DEBUGGING.md, _make restore-organization refuses_](../DEBUGGING.md#make-restore-organization-refuses).

The run's id is a new one each time. A wrapper that logs who ran it can pass its own
with `--operation-id <id>` (`OPERATION_ID=<id>` with make; 1 to 64 letters, digits, dots, colons, dashes or
underscores): the operator event, the organization's audit entry and the log lines all
carry it. Pulse records the name, the login and that id as given, and verifies none.
A wrapper meant to **restrict** who runs it calls `manage.py restore_organization` in
the `api` container with an argument list, never `make`: make runs a `$(shell ...)`
written in any value it is given.

## Sending mail

Pulse sends mail through one SMTP relay the operator chooses: a company
workspace's relay, Amazon SES, Postmark or another; every provider speaks SMTP
([ADR 0045](adr/0045-outgoing-email.md)). It mails password reset links and
their notices, invites ([README, _People_](../README.md#people-invites-the-member-list-roles-and-ownership)), second-factor notices, alerts to email
destinations ([README, _Alert destinations_](../README.md#alert-destinations)) and `make send-test-email`'s message.
Without a relay (`PULSE_EMAIL_HOST` blank, the production template's default) mail
is off.

Every message goes through `core.mail.send`, from a background task: never while
serving a request, never inside the caller's transaction. It is plain text, one
connection a message, and nothing passed in can add a header. Before sending it
reserves a slot under two limits, counted in Postgres: `PULSE_EMAIL_MAX_PER_MINUTE`
for the installation and `emails_per_hour` (100) for the organization; over one,
the message is held back and its caller told when a slot frees. Each message
leaves one row in `outgoing_mail`: its kind, organization, the recipient's domain,
the result (`sent`, `refused_permanent`, `refused_temporary`, `unavailable`,
`rate_limited`, or `sending` while the relay talks) and the relay's code. Never
the address, the subject or the body. Rows go after 30 days (_Data retention_).

Setting up a relay, on the production host, in the repository's folder. Steps 1
and 2 are done by whoever owns the sending domain and the relay account.

1. **At the relay's provider**: create an SMTP login for Pulse and note the host,
   the port and whether it wants STARTTLS (usually port 587) or TLS from the first
   byte (usually 465). Allow the sending address (`alerts@<your domain>`) if the
   provider asks. Undo: delete the login at the provider.
2. **In the sending domain's DNS**, the records the provider gives, so receivers
   trust mail from the relay in your domain's name:
   - SPF, a TXT record on the domain: `v=spf1 include:<the provider's SPF domain> ~all`
     (added to the domain's existing SPF record if it has one: one per domain);
   - DKIM, the record the provider gives at `<selector>._domainkey.<your domain>`;
   - DMARC, a TXT record at `_dmarc.<your domain>`:
     `v=DMARC1; p=none; rua=mailto:<an address that reads reports>`, moved to
     `p=quarantine` once the reports show only the relay sending.

   Undo: delete each record (mail sent meanwhile may land in spam).
3. **In `.env`**, with the values of step 1:

   ```
   PULSE_EMAIL_HOST=<the relay's host>
   PULSE_EMAIL_PORT=587
   PULSE_EMAIL_USER=<the login>
   PULSE_EMAIL_PASSWORD=<its password>
   PULSE_EMAIL_SECURITY=starttls
   PULSE_EMAIL_FROM="Pulse <alerts@<your domain>>"
   PULSE_EMAIL_MAX_PER_MINUTE=<the relay's own limit a minute, 60 if none>
   PULSE_PUBLIC_URL=https://<the host people open Pulse at>
   ```

   Undo: `PULSE_EMAIL_HOST=` (blank) turns mail off again.
4. **Restart what reads it**: `make up`. `api`, `worker`, `deliveries`, `scheduler` and `beat` read `.env` at
   start; a bad value stops them, naming it (`pulse.E017` to `pulse.E023`, `pulse.E031`,
   [README, _Troubleshooting_](../README.md#troubleshooting)). Undo: the `.env` of before, then `make up`.
5. **Try it**: `make send-test-email TO=<your address>`. It prints
   `relay answered 250` with the relay's words, and the `Message-ID`, and the message
   reaches your mailbox. If it ends with `MailRefused` or `MailUnavailable`:
   [DEBUGGING.md](../DEBUGGING.md), _Mail is not arriving_. Undo: none, the message is
   sent.
6. **Check the domain**: in the received message's headers ("Show original"),
   `Authentication-Results` must say `spf=pass`, `dkim=pass` and `dmarc=pass`, and
   the message must not be in spam. A `fail` is step 2's: fix the record, wait for
   its TTL, and send again.

In development nothing needs setting: `.env.example` points Pulse at Mailpit, whose
page is http://127.0.0.1:8025 ([DEVELOPMENT.md](DEVELOPMENT.md)).

## How many worker processes

A check keeps one process of `worker` until its target answers, or until the monitor's
timeout. While others are active, one organization gets at most 2 of them
(`PULSE_CHECKS_PER_ORGANIZATION`), and never more than half, so the rest stay free for
everyone else when its targets hang. An organization that is alone gets them all: nobody
else has a check running or due within the next 90 s
([ADR 0069](adr/0069-fairness-between-organizations.md)).

_Processes = checks per second / 13 + 2 for each organization that may hang at the same
time_, rounded up. Checks per second: add up 1 / interval over the monitors; 100 monitors
every 30 s are 3.3. 13 is what one process does with targets that answer in 50 ms: with
slower ones, count 1 / (their answer in seconds + 0.03).

| `PULSE_WORKER_CONCURRENCY` | One organization's share | Checks per second for the others while one hangs | Monitors at 30 s | With 25 checks per second, how many may hang | `PULSE_WORKER_MEMORY` |
| --- | --- | --- | --- | --- | --- |
| 2 | 1 | 13 | 390 | none | `960m` |
| 4, the default | 2 | 26 | 780 | 1 | `960m` |
| 8 | 2 | 78 | 2,340 | 3 | `960m` |
| 12 | 2 | 130 | 3,900 | 5 | `1280m` |

4 processes with 25 checks a second, and 12 with 67 and three organizations hanging, were
measured; the others are the rule. Each process takes about 75 MiB (361 MiB for 4, 665 for
8, 965 for 12), measured in the first minutes after a start: look at `docker stats` after a day.

**On a host with too few processes for its checks, one organization that hangs costs the
others more than it did before organizations had a share.** Checks are no longer dropped when they are late, so the
others' wait longer: with 67 checks a second on 4 processes, 57 s late at p95 instead of
37, and 34 a second served instead of 50 (measured). Add processes before that happens.

To see whether a host is there, on the host, in Pulse's folder (2 minutes, changes
nothing):

```bash
docker compose exec -T redis redis-cli -n 0 -r 60 -i 2 llen celery | sort -n | head -1
```

It reads how many tasks wait for `worker`, 60 times, and prints the lowest number.

- `0`: the worker caught up at least once, so it has enough processes for now. Not on an
  installation of 10 organizations or fewer: the number leaves out what `worker` has
  already fetched, up to 4 messages for each process, and all of so few organizations'
  checks fit in there. Go by the rule above.
- More than `0`: it never caught up, so checks run late or soon will. Set the processes
  by the rule above. If they already follow it, more organizations may be hanging than it
  counts, or `worker` is stopped: `docker compose ps worker`.

The limit of 2 minutes is simulated, not measured: with the processes of the rule the
queue was empty at least every 80 s, with one organization hanging too; with too few it
was never empty in 10 minutes. `/ready/pipeline` does not show it: its `checking` stays
`ok` while checks end, however late.

- **A small host** keeps 4. Two organizations whose targets hang at the same time fill
  it: the others' checks then start late (simulated: more than 40 s), and none is
  skipped for good. More processes are the cure.
- **A big, healthy organization with slow targets is the one that pays for the limit.**
  100 monitors every 30 s whose targets take 2 s need 7 processes. While others are active
  they get 2, so each is checked about every 100 s instead of every 30 s.

**Who is held back.** An organization is held back when it uses its whole share and one of
its checks has waited more than 10 s behind the others of its own. `scheduler` logs it, at
most every 5 minutes for each organization. On the host, in Pulse's folder (changes nothing):

```bash
docker compose logs --since 1h scheduler | grep 'wait behind'
```

Each line names the organization and says how many of its checks have waited more than
10 s, behind how many of its own, and for how long the first has waited. The total of all
organizations is `held_back` in [`/ready/pipeline`](../README.md#health-and-readiness),
with the metrics token; `null` means that no tick has said so for 15 s. Either none comes
(look at `scheduler` and `beat`), or the queue is full, or one organization's visit fails:
`scheduler`'s log names the last two.

- **Many organizations at the same time: it is the worker, not their targets.** Checks that
  wait for a process use the share too, so a `worker` that is stopped or has too few
  processes holds back everyone with more monitors due than its share. Look at
  `docker compose ps worker` and at the number of waiting tasks (above), and add processes
  by the rule. A higher share would make the others later.
- **Its targets hang**: the limit does its work, nothing to do.
- **Its targets answer, slowly**: raise `PULSE_CHECKS_PER_ORGANIZATION`, and the processes
  with it, by the rule above with the new number in the place of 2. More than half of the
  processes counts as half. It holds for every organization.

To change them, in `.env`: `PULSE_WORKER_CONCURRENCY` with `PULSE_WORKER_MEMORY`, and
`PULSE_CHECKS_PER_ORGANIZATION`, then `make up`. Undo: the old values, then `make up`. All containers must read the same
value: set it nowhere else. A `worker` started with fewer processes than it says logs
the error `This worker has fewer processes` and works on, with less or no protection. The value is one
`worker` container's. Raise it rather than run several: an organization that is alone gets
the processes of one container only.

## Data retention

A check is kept as its own row for a week. Before it goes, its hour is summed up
into one row of `check_hours` per monitor: how many checks, how many failed, and
their latencies counted in buckets. The row also counts each status code received
(`status_counts`, `{"200": 57, "503": 3}`) and each cause of failure
(`error_counts`, `{"timeout": 2}`), and keeps the latencies of correct answers apart
(`passing_latency_buckets`, `up` and `degraded` checks), so an outage's timeouts do
not hide how fast the endpoint answers. A monitor's breakdown reads them (_A
monitor's breakdown_). Hours
rolled up before they existed have `{}` in them; only development and load-test
databases have such hours. The hourly rows are kept for 91 days, one
more than the longest window the status page and the uptime endpoint read, so neither
table grows with time. Each row also holds the milliseconds of the hour its checks
stand for (`judged_ms`, `down_ms`, `degraded_ms`, `maintenance_ms`,
[ADR 0065](adr/0065-reports-by-time.md)), and whether that time was estimated
(`time_estimated`). An hour that only an earlier check stands for has a row with
`checks` 0. Uptime and coverage are read from these times.

Each of the two deletions is one `DELETE`: no row passes
through the worker, and a week of checks of 500 monitors goes in under a second.

Each complete day is then summed up once more, into one row of `check_days`
per monitor and team: the same counts, jsonb counts and times as the hours, the
`invalid_checks` that were no result, the time the monitor was monitored outside
maintenance (`eligible_ms`: time no check stands for is in it, never left out) and
the checks its interval asked for (`checks_due`). `time_estimated` is true when an
hour of the day was, and `coverage_line` is `PULSE_LOW_COVERAGE_PERCENT` as it was when the
day was stored. A monitor moved during a day has one row per team, each
hour going to the team it was in when the hour began (`monitor_team_periods`).
Days and months are UTC for every organization (the owner's decision,
2026-12-15): a team in UTC-8 sees a month that starts at 16:00 local time. A day
is stored once its last hour has settled, about ten past midnight UTC, and is
never changed again: deleting the monitor's checks and hours later, or the
monitor, leaves it as it was. These rows hold ids, counts, status codes and cause
names, nothing else, and are kept `PULSE_DAILY_ROLLUP_DAYS` days (default 400:
the current month and the 12 before it); so are the team periods that ended within
them, and a monitor's current period whatever its age. The reliability report
reads them ([ADR 0055](adr/0055-reliability-reporting.md)). The periods each monitor
was monitored in, with its interval (`monitor_interval_periods`), are kept as long;
coverage is measured against them ([ADR 0065](adr/0065-reports-by-time.md)). Once an
hour is summed up, the changes of a monitor's interval that began and ended inside it
become one row of `folded_hours`, so a monitor changed thousands of times an hour costs
a report no more than any other. The log line `roll_up_checks: <slug> (<id>) has
more interval periods than one run looks at` means that 20 s were not enough for an
organization, or that a lock was not free within a second. The newest are folded first,
the next runs go on, and its figures are right meanwhile. The same goes for each
availability target with the day it applied from (`monitor_target_versions`,
`team_target_versions`), a purged monitor's and a deleted team's too; the one in
force on the oldest day kept stays, whatever its age. A purged monitor
leaves its ids and times (`purged_monitors`) and the kind, times and ending of
each incident (`incident_summaries`), never its name, URL or an incident's cause;
they go at the same horizon ([ADR 0059](adr/0059-purge.md)).

The first run after the upgrade starts `PULSE_DAILY_ROLLUP_DAYS` days back, at the
first day a monitor existed if later, and stores 31 days per run, so 400 days take
13 hourly runs. Days whose hourly rows were already gone are stored as days without
checks. 31 days of 500 monitors took 5 s on a development laptop.

The first three runs after an upgrade from v0.2.0 also estimate the time of the hours it
had summed up, 31 days a run, about 5 s each for 500 monitors. Until a run has reached
an hour, each read estimates it the same way, so no figure changes. `check_hours` roughly
doubles on disk while they do (208 MB became 435 MB for 500 monitors), and later rows
reuse the space.

Beat queues the job at ten past every hour (`monitors.tasks.roll_up_checks`), and
a worker runs it. To see what it did, search the worker's log for its one line
per run, and for the organizations it skipped:

```bash
docker compose logs worker | grep -E "rolled up|roll_up_checks skipped"
```

It prints lines such as
`rolled up 72 monitor hours and 3 monitor days, deleted 0 checks, 0 old hours and 0 old days`.

Each organization is rolled up in one transaction that waits at most 1 s for a
lock (`ROLL_UP_LOCK_TIMEOUT_MS`). An organization whose table a migration holds is
skipped with `roll_up_checks skipped <slug> (<public id>): waited 1000 ms for a
lock; the next run catches up` at `WARNING`, and the others are rolled up; the next run sums up
every hour it missed, and no check is deleted before its hour is summed up.

To run it now and not at ten past (`make rollup`): `celery call` puts one message
on the queue and prints its id, and the worker picks it up within a second. The
message can be sent from any container that has the code, so `{api|worker|beat}`
all work (type one of them); the job itself always runs in `worker`. `celery call`
sends from `public`, as beat does, which suits the jobs that run in `public` or
visit every organization from there. It cannot name an organization, so a task
for one organization, such as `run_check`, sent this way fails: its tables are not
in `public`.

```bash
docker compose exec {api|worker|beat} celery -A config call monitors.tasks.roll_up_checks
```

What a reader of the API sees:

- Uptime and the check count are exact for every window.
- `p95_latency_ms` is the nearest rank: the smallest latency that at least 95% of
  the checks did not exceed. Over 7 days it is read from the checks and is exact.
  Over 30 and 90 days it is read from the buckets: within 5% of what the checks
  themselves would give, then rounded to a whole millisecond. The hours store
  buckets and not their own p95 because percentiles of separate hours cannot be
  combined: the average of hourly p95 was tried first and said 460 ms where the
  rows said 193.
- A 30- or 90-day window starts at the top of an hour.
- The breakdown reads the same windows: its counts are exact for every window,
  and its p95s are like uptime's.

`PULSE_RAW_CHECK_DAYS` (default 7) is how long raw checks are kept; a window up
to that long is always computed from them. It must be at least both thresholds,
which count raw checks ([CONFIGURATION.md, _Choosing N and M_](CONFIGURATION.md#choosing-n-and-m)).
One exception: while a monitor has an open incident, its newest checks that can end
it (10 at most by default) are kept, however old. They go at the first run after it
ends. Options, measurements and what it
costs: [ADR 0024](adr/0024-check-retention.md).

### Ended sessions, old account events and recovery proofs

A session that was logged out, ended or expired is kept for 30 days, then deleted
with its refresh tokens. An account event is kept for 90 days. A recovery proof is
kept until 30 days after its 15 minutes run out, whether it was used, ended early
or not. Beat queues the three jobs every day, at 03:00 UTC
(`accounts.tasks.delete_ended_sessions`), 03:05 UTC
(`accounts.tasks.delete_old_account_events`) and 03:10 UTC
(`accounts.tasks.delete_old_recovery_proofs`), and a worker runs them, in
`public`. Their one line per run each, in the worker's log:

```bash
docker compose logs worker | grep -E "ended sessions|account events|recovery proofs"
```

They print lines such as `deleted 3 ended sessions`, `deleted 120 account
events` and `deleted 1 recovery proofs`. To run one now, `celery call` puts one message on the queue, as for the
roll-up (_Data retention_): from any of `{api|worker|beat}` (type one of them),
and the worker runs it, in `public`, within a second.

```bash
docker compose exec {api|worker|beat} celery -A config call accounts.tasks.delete_ended_sessions
docker compose exec {api|worker|beat} celery -A config call accounts.tasks.delete_old_account_events
docker compose exec {api|worker|beat} celery -A config call accounts.tasks.delete_old_recovery_proofs
```

Run twice, the second deletes nothing.

A password-reset link that was never used is deleted a day after it expired, or after
its mail failed for good (a used one is deleted when used), at 03:25 UTC
(`accounts.tasks.delete_expired_password_resets`), in `public`, with the line
`deleted 2 expired password resets`. To run it now:

```bash
docker compose exec {api|worker|beat} celery -A config call accounts.tasks.delete_expired_password_resets
```

### Ended API keys

An API key revoked or expired more than 90 days ago is deleted. Beat queues the
job every day at 03:15 UTC (`apikeys.tasks.delete_ended_keys`), after the three
above, and a worker runs it in each organization; one organization that fails
does not stop the others, and the task fails at the end, naming it. Its one line
per run, in the worker's log:

```bash
docker compose logs worker | grep "ended API keys"
```

It prints lines such as `deleted 2 ended API keys`. To run it now, as above, from
any of `{api|worker|beat}` (type one of them); it visits every organization from
`public`:

```bash
docker compose exec {api|worker|beat} celery -A config call apikeys.tasks.delete_ended_keys
```

Run twice, the second deletes nothing.

### What the grace period keeps

`PULSE_GRACE_DAYS` (default 30) is how long a deleted monitor, destination or
organization can be restored. It is not how long raw checks or backups are kept:
each has its own setting. The one exception is a deleted organization's raw checks,
which stay for the whole grace period.

| Data | How long | After a restore |
|---|---|---|
| Raw checks of a deleted monitor | `PULSE_RAW_CHECK_DAYS` (7) from the check, as if it were live | restored later than that, it has its hourly sums, daily figures and incidents, no raw checks, and `latest_check` null until its next check |
| Raw checks of a deleted organization | until its restore or its purge: no job runs in it, the hourly roll-up included | the first hourly run sums them up, then deletes those older than `PULSE_RAW_CHECK_DAYS` |
| Hourly sums | 91 days from their hour (a deleted organization's wait for its restore or its purge, for the same reason) | a 30- or 90-day window reads them; the time it was deleted has no checks |
| Dumps | `PULSE_BACKUP_KEEP_DAYS` (7) and the off-site retention (35), counted from the dump | not used: a restore within the grace period reads the database, never a dump |

The end of the grace period is not a date by which everything is erased:

- **What the purge removes** (_The purge_, below) goes the night after `purge_after`
  at the earliest. A monitor or a destination can wait for a later night, and
  `PULSE_PURGE_ENABLED=false` removes nothing.
- **What stays in the database after it**: a monitor's name, URL origin and assertions,
  and a destination's name and configuration (an email destination's address), in the
  organization's audit entries, until audit retention is built or the organization is
  purged; a destination's name on its row while a delivery names it; and the figures
  and stripped delivery history that _The purge_ lists. A purged organization leaves its
  ids, dates and slug, and its entries in the operator log.
- **Dumps on the host** hold what was purged until the last dump made before the
  purge expires (`PULSE_BACKUP_KEEP_DAYS`).
- **Off-site copies** hold it at least as long as their own retention, and longer where
  the storage decides: an append-only server prunes on its own schedule, and Object
  Lock keeps old versions until the lock and the bucket's lifecycle rule let them go
  ([README, _The off-site copy_](../README.md#the-off-site-copy)).

### The purge

A deleted monitor is kept until its `purge_after` ([README, _Deleting a monitor_](../README.md#deleting-a-monitor)); then
the purge removes it for good: its checks, hourly rows, incidents and alerts. Its
daily figures stay, with its id, team and times (`purged_monitors`) and the kind,
times and ending of each incident (`incident_summaries`), so the reliability
report for any period it lived in gives the same figures, with `name` null.

Its delivery history stays too, stripped: each notification about it, its
deliveries and their attempts remain in the delivery log ([README, _The delivery log_](../README.md#the-delivery-log))
with their ids, status, reason, attempt counts, status codes and times, so a
failed alert is still on record after the monitor is gone. What could name it or
its client is cleared: the alert's payload (the monitor's name, the cause, who
deleted it), each delivery's last error and each attempt's error and shown
target. A stripped notification is never sent again. These records are stripped,
not anonymous: their ids and times can still be joined to other records. They are
kept until the deliveries' retention, which is not built yet, or until their
organization goes.

Its name, URL, assertions, contact and incident causes are not kept in Pulse's
tables; the audit log still has them until audit retention (ticket 60). What it
keeps and why: [ADR 0059](adr/0059-purge.md).

A deleted organization past its `purge_after` goes first: its schema is dropped
with everything in it (monitors, teams, destinations, deliveries, keys, its audit
log), its memberships and invites are deleted, and its row is kept with its id,
public id, schema name, dates and slug, nothing else (no name, no creation time,
no reason), so that its ids and schema name are never given again. Its former
members' accounts stay and still log in. Its slug is held `PULSE_SLUG_REUSE_DAYS`
days (90 by default, the setting at the purge counts; an operator's hold is never
shortened), then the first run after the hold releases it: the row loses the slug,
and the next sign-up with it gets a new organization, with a new id, schema and
public id. The hold exists because links, widgets and bookmarks built on
`/t/<slug>/...` still say the slug: after the release they show its new holder.
`make hold-slug` keeps one for ever ([README, _Deleting and restoring an organization_](../README.md#deleting-and-restoring-an-organization)).
Each purge writes `organization.purged` to the operator log (_What is recorded_),
with its dates and the memberships and invites removed. A request or a task still
running in the schema when it is dropped stops at its next statement: a request
answers 404 as an unknown slug, a task stops, both with a WARNING
(`request_stopped_organization_gone`, `task_stopped_organization_gone`), never
reading another schema in its place. An organization `make migrate` is migrating
that moment waits for the next night.

Beat queues it every day at 03:30 UTC (`orgs.tasks.purge_deleted`), and a worker
runs it in each organization, one monitor per transaction, on the database's
clock. A monitor waits for a later run, with a line saying why, while its last
days are not stored by the hourly roll-up yet, or while a delivery about it is
being sent (a worker holds it under its lease, minutes at most). A delivery about
it still waiting to be tried is not waited for: it ends `skipped`,
`monitor_deleted`, and stays in the delivery log. A monitor that fails is left as
it was, the others go on, and
the task fails at the end, naming it. One line per organization or monitor purged or waiting, per slug released, and
one summary per run, in the worker's log:

```bash
docker compose logs worker | grep "purge"
```

It prints lines such as `purged organization <public id> (globex): memberships 4,
invites 1`, `slug of organization <public id> released` (the slug itself is not
logged), `purged monitor 12 in acme (<public id>): alerts 2,
incidents 1, checks 1440, hours 168, notifications_stripped 2,
deliveries_stripped 2, attempts_stripped 2, deliveries_ended 0,
deliveries_failed 1, deliveries_expired 0` (the first four removed, the stripped
ones kept, `deliveries_ended` the waiting ones it ended, and how many of those
kept had failed or expired) and `purge: purged monitor 1, organization 1;
waiting 0; failed 0; slugs released 1; 35 ms`.

What it would do now, one line per organization (with the monitors and checks in
its schema), monitor or destination past its `purge_after` (`purge`, or `wait:`
and why) and per slug past its hold (`release`), with the same counts, with no
lock and no write, typed in the checkout on the host:

```bash
make purge-dry-run
```

To run it now, as the night's run does, and print its summary (no undo but a
backup: [RESTORE.md](RESTORE.md)):

```bash
make purge
```

A deleted destination past its `purge_after` goes the same night, after the
monitors. Its deliveries stay in the delivery log, stripped the same way: each
delivery's last error and each attempt's error and shown target are cleared,
their status, reason, counts and times kept. The notifications they belong to are
not touched: other destinations share them, and their deliveries are still sent
and retried as before. The row is deleted when no delivery names it, else emptied
(its sealed URL and secret, its key id and its configuration removed) and kept by
name, type and scope while a delivery names it, then deleted by the run after the
last one is gone (the deliveries' retention, not built yet, removes them; until
then it stays). Its name stays with it, and can say more than it should ("CEO
personal mail"): name a destination for its purpose. It waits, as a monitor does,
while a delivery to it is being sent under its lease; one still waiting to be
tried ends `skipped`, `destination_deleted`. Its audit entries keep its
configuration (SECURITY.md, _What is still open_). Lines read `deleted destination
4 in acme (<public id>): deliveries_stripped 0, ...` or `emptied destination 5 in
acme (<public id>): deliveries_stripped 3, attempts_stripped 4, deliveries_ended
0, deliveries_failed 1, deliveries_expired 0`; the dry run says `delete`, `empty`
or `wait:` for each.

Run twice, or twice at once, the second purges nothing more.
`PULSE_PURGE_ENABLED=false` ([CONFIGURATION.md](CONFIGURATION.md)) switches it off without a release:
it then logs `purge off: monitor 12 in acme (<public id>) left as it is` for each,
and `purge off: slug of organization <public id> not released`, removes and
releases nothing, and every start warns (`pulse.W004`) until it is on again. Purged
rows stay in the dumps until `PULSE_BACKUP_KEEP_DAYS` and the off-site retention
remove them. A whole restore brings back what its dump held: what was purged since
comes back deleted, and the next run (or `make purge`, step A11 of
[RESTORE.md](RESTORE.md)) removes it again; what was deleted after the
dump was made comes back as it was then, not deleted. Restoring one purged
organization (`make restore-tenant`) is refused, naming its public id.

### Invites

Invites are not deleted: a used, revoked or expired one stays in `invites`, with
the invitee's email, until its organization is purged. Who invited whom is in the
audit log (_What is recorded_); deleting old invites is later
([ADR 0040](adr/0040-invites-without-email.md), _When to revisit_).

### Audit entries and operator events

Neither is deleted yet: an organization's audit entries stay until its schema is
deleted, and operator events stay for good (_What is recorded_).

### Outgoing mail records

Each message Pulse sends or holds back leaves one row in `outgoing_mail`, in
`public` (_Sending mail_), kept 30 days. Beat queues the job every day at 03:20
UTC (`core.tasks.delete_old_outgoing_mail`), after the others, and a worker runs
it in `public`. Its one line per run, in the worker's log:

```bash
docker compose logs worker | grep "outgoing mail records"
```

It prints lines such as `deleted 12 outgoing mail records`. To run it now, as
above, from any of `{api|worker|beat}` (type one of them):

```bash
docker compose exec {api|worker|beat} celery -A config call core.tasks.delete_old_outgoing_mail
```

Run twice, the second deletes nothing. 30 days is a constant
(`core.mail.OUTGOING_MAIL_KEPT`).

## What is recorded

Every change a person, an API key or Pulse itself makes to an organization writes
one audit entry in that organization's schema (`audit_events`), in the change's own
transaction: the change and its entry commit together, or neither does. A refused
change (400, 403, 404, 409, 429, 503) and a read write nothing; a change that
changes nothing (a `PATCH` sending the stored values) writes nothing either
([ADR 0044](adr/0044-audit-log.md)).

| Actions | When |
| --- | --- |
| `monitor.created`, `monitor.updated`, `monitor.moved`, `monitor.deleted`, `monitor.restored` | a monitor is made, changed (its maintenance window included), moved to another team (a deleted one to organization level when its team is deleted), deleted (with `deleted_at`, `purge_after` and the incidents it closed) or restored |
| `monitor.purged` | the purge removed a deleted monitor past its `purge_after` (by `system`, _The purge_) |
| `monitor.contact_set`, `monitor.contact_cleared` | its contact is set, cleared, or steps down |
| `incident.opened` | an incident is opened by hand (automatic incidents are monitoring data, not recorded) |
| `team.created`, `team.updated`, `team.deleted` | a team is made, renamed or given a threshold, or deleted |
| `team.member_added`, `team.member_role_changed`, `team.member_removed`, `team.member_left` | a team's people |
| `invite.created`, `invite.revoked`, `invite.resent`, `member.joined` | an invite made, revoked (by a person, or by Pulse when a demotion or a transfer revokes it), mailed again with a new token, used; the operator's owner invitation made or resent (by `system`) |
| `member.promoted`, `member.demoted`, `organization.ownership_transferred` | roles and the transfer of ownership |
| `api_key.created`, `api_key.revoked` | an API key made or revoked (never the key) |
| `destination.created`, `destination.updated`, `destination.deleted`, `destination.restored`, `destination.purged` | a destination made, changed, deleted, restored, or emptied or removed by the purge (by `system`); never its URL or secret |
| `delivery.retried` | a failed or expired delivery sent again by hand |
| `organization.deleted`, `organization.restored` | the owner deleted the organization, or restored it before its `purge_after`; the operator restored it (by `system`, with `restored_by` `operator`, never the operator's name) |
| `organization.created` | a signup, or the operator creating it (by `system`), in the new organization's log |

Each entry says who acted (a person's email and account id, `key:<prefix>` for an
API key, or `system`) with their organization role and their role in the target's
team then; the action; the target (`monitor`, `team`, `member`, `invite`,
`api_key`, `destination`, `delivery`, `organization`) and its id as the API shows it; the person the change is
about; the fields that changed, each with its before and after; the request id; and
the time on the database's clock. Logins, sessions and other account events are in
`GET /me/activity`, not here. Passwords, tokens, keys and recovery proofs are never
recorded ([SECURITY.md](../SECURITY.md), _In the audit log_).

Nothing reads entries through the API yet: an operator reads them with SQL, in the
organization's schema (its name is `org_` and the organization's id):

```bash
make psql
```

then, in `psql`, for Acme (`slug = 'acme'`), the newest twenty:

```sql
SELECT format('SET search_path TO %I', schema_name) FROM organizations WHERE slug = 'acme' \gexec
SELECT at, actor_email, actor_role, action, target_type, target_id, changes FROM audit_events ORDER BY at DESC, id DESC LIMIT 20;
```

Operator acts go to `public.operator_events`, which outlives the organization they
concern: an organization created (`organization.created`, actor `signup`,
`seed_demo`, `loadtest` or the operator), an owner invitation issued or resent
(`owner_invite.issued`: its id, its end and the one it replaced, never the email or
the token), an organization nobody joined dropped
(`organization.dropped_unclaimed`), a recovery proof issued or ended (`recovery.issued`,
`recovery.ended`), every session ended (`sessions.ended`), secrets sealed again
under a new key (`secrets.reencrypted`, one per batch), a second factor reset
(`mfa.reset`), an organization deleted by its owner (`organization.deleted`) or
restored by its owner, actor `api`, or by an operator, with the reason
(`organization.restored`), an operator's restore refused, with its outcome
(`organization.restore_refused`), a slug held for ever (`slug.held`, with
its reason), an organization purged (`organization.purged`, actor `purge`, with its
dates and the memberships and invites removed), an organization restored
from a dump or its restore undone (`organization.restored_from_dump`,
`organization.restore_undone`). Each names the operator (`OPERATOR=`, else the
login) and the login that ran it. `make operator-log` prints them; on a fresh
`make seed`, then `make end-sessions OPERATOR="Ops Carol"`:

```text
2026-12-11T02:46:09.778497+00:00  organization.created  acme  actor=seed_demo ran_by=  request=  {"name":"Acme","slug":"acme"}
2026-12-11T02:46:10.145613+00:00  organization.created  globex  actor=seed_demo ran_by=  request=  {"name":"Globex","slug":"globex"}
2026-12-11T02:46:10.754485+00:00  sessions.ended  -  actor=Ops Carol ran_by=carol  request=  {"sessions_ended":0}
```

Known limits: anyone with database access can change or delete entries and
operator events, and they are kept without end (an append-only trigger and
retention come with reading them over the API); a request id may be chosen by the
caller, so grouping by it is a hint; a whole-database restore rewinds the operator
log to the dump; changes made with SQL or outside the services write no entry
(`make seed` writes its people and team directly; its monitors are recorded). [ARCHITECTURE.md](../ARCHITECTURE.md), _Known limits_, lists them all.

## Logs

Every process (`api`, `worker`, `deliveries`, `scheduler`, `beat`) writes one JSON
object per line to stdout,
where Docker collects it ([ADR 0017](adr/0017-json-logs-and-request-ids.md)).

```bash
docker compose logs -f api worker deliveries                   # as written
docker compose logs --no-log-prefix api | jq -R 'fromjson?'    # readable
docker compose logs --no-log-prefix worker deliveries scheduler | jq -R -c 'fromjson? | select(.level == "ERROR")'
```

`jq -R 'fromjson?'` skips the few lines that are not JSON, such as runserver's
start-up banner in development.

| Key                                         | On                                                        |
| ------------------------------------------- | --------------------------------------------------------- |
| `time`, `level`, `logger`, `message`        | every line                                                |
| `request_id`                                | every line written while a request is served, and by a task that request queued |
| `organization_id`, `organization`           | every line written for an organization: while a `/t/<slug>/` request is served, while a task runs in its schema, during its pass of the tick or the roll-up, and by work run after a commit there. Its public id, then its slug as in the URL. Absent in public. Search one organization's lines by `organization_id`: a slug can belong to another organization later |
| `task_id`, `task`                           | every line written inside a Celery task                   |
| `method`, `path`, `status`, `duration_ms`   | `request finished`, one per request. A `path` over 128 bytes is cut, and ends with its length: `... (1300 characters)` |
| `exc_info`                                  | a line that logs an exception: the traceback, as one string |
| `api_key_id`, `api_key_prefix`              | every line written while a request made with an API key is served: the key's id and its 8 shown characters. `api_key_created` and `api_key_revoked` carry `api_key_id` too, for the key they changed |

`PULSE_LOG_LEVEL` sets the level for all five.

### What a check writes

A healthy check writes nothing: its result is in Postgres, 7 days as itself and then in the
hourly and daily figures (_Data retention_). `worker` writes a line, naming the monitor, when:

| Line | Level | What happened |
| --- | --- | --- |
| `monitor 5 outcome=down error=timeout in 10.0 s`, or `outcome=degraded` | `INFO` | the check was not `up` |
| `monitor 5 outcome=up error=None in 31.4 s` | `INFO` | the target answered well, but the task took longer than the monitor's `timeout_s`, from the moment a process took it: the rest was spent in Pulse, on a lock, a slow database, or a second check after the worker stood still (below) |
| `monitor 5 outcome=up error=None in 0.2 s, after its next check was due` | `INFO` | it ended after the monitor's next check was due. Usually it waited: behind its organization's own checks, or for a process ([_How many worker processes_](#how-many-worker-processes)); a lock, or a target nearly as slow as the interval, does it too |
| `monitor 5 is already being checked, skipping` | `INFO` | the check before it still runs, or was killed less than 90 s ago |
| `monitor 5 was deleted before its check ran` | `INFO` | nothing was checked |
| `monitor 5: the lock expired before the check finished` | `WARNING` | the check outlived its 90 s lock, so another may have run beside it |
| `monitor 5: the worker stood still for 1503 ms during its check (timeout), checking again` | `WARNING` | the worker's process was held up (a frozen host, a paused container), so the target was checked again and the second result counts. In place of `checking again` it can say why not: [DEBUGGING.md, _A healthy target's checks fail now and then_](../DEBUGGING.md#a-healthy-targets-checks-fail-now-and-then) |
| `monitor 5: the message for its check waited too long in the queue and was dropped` | `WARNING` | it waited 10 minutes: `worker` was stopped, or has too few processes ([_How many worker processes_](#how-many-worker-processes)). The monitor stays due and is checked by a later message |
| `monitor 5: its check ended without a result: <error>` | `ERROR` | it raised (the traceback is in Celery's line beside it), was killed at 75 s (`TimeLimitExceeded`), or its process died (`WorkerLostError`, often for memory) |

The last two, except for a check that raised, name no organization: Celery's main process writes them.
Monitor ids repeat across organizations.

So a quiet `worker` is a healthy one, or a stopped one: `/ready/pipeline` tells them apart
([README, _Health and readiness_](../README.md#health-and-readiness)). For a line
per healthy check, set `PULSE_LOG_LEVEL=DEBUG` in `.env`, then `make up`; the libraries' debug
lines come with it. Undo: `PULSE_LOG_LEVEL=INFO`, then `make up`.

### How long logs are kept

Docker keeps the newest 100 MB of each container's log and deletes the oldest lines first:
the default of its `local` driver, which `compose.yaml` names for every service. That is
0.8 GB at most for the 8 containers of a release host. A log also starts again whenever
its container is recreated, as an upgrade does.

How many days that is depends on what is written. From the measured bytes a line, counting
80 MB kept (78 MB is the least measured):

| Container | At 100 monitors every 30 s | At 1,000 every 60 s |
| --- | --- | --- |
| `worker`, 1 check in 100 not `up` (an assumption) | 85 days | 17 days |
| `worker`, every check failing | 20 hours | 4 hours |
| `scheduler`, one tick every 5 s | 4 days | 4 days |
| `api`, one request a second (an assumption) | 3 days | 3 days |

What must outlast that is in Postgres, not in the log: audit entries, operator events,
sign-ins and every check (_What is recorded_, _Data retention_). The text of an error is in
the log only.

**`api`'s log is not evidence.** Anyone who can reach Pulse adds lines to it without logging in,
and the oldest go first. A refused request (a 4xx) writes less than 1 KB, whatever it sends,
and one that fails with a 500 writes its traceback, 4 to 5 KB. Nothing limits how many arrive: one client on the same machine, at 3,200 requests a second,
needs about 34 seconds to push out everything before it. So:

- What a person or an API key **changed** is safe: audit entries are in Postgres.
- What an API key only **read** is in this log and nowhere else
  ([SECURITY.md, _What is still open_](../SECURITY.md#what-is-still-open)). An installation that
  must be able to answer that sends its logs to a store, as below, where a flood adds lines
  and deletes none.

Your proxy keeps a log of its own, which may hold whole URLs and headers, tokens among them: what it keeps, and for
how long, is set there.

To keep logs longer, send them to a store, or let an agent of yours read Docker's files
(those of `local` are for Docker alone; use `json-file`). On the host:

1. In `/etc/docker/daemon.json`, name the driver and its options, a limit among them for
   `json-file`, beside what the file already holds:

   ```json
   {"log-driver": "json-file", "log-opts": {"max-size": "20m", "max-file": "5"}}
   ```

2. `sudo systemctl restart docker`: Docker reads the file. Pulse stops for those seconds.
   Undo: put the file back, then the same command.
3. `docker run --rm --log-driver json-file hello-world`, with your driver's name: it prints
   a greeting. `failed to initialize logging driver` means this host cannot use it, and
   Pulse's containers would not start with it either: stop here. Nothing to undo.
4. `PULSE_LOG_DRIVER=json-file` in `.env`, then `make up`: every container is recreated,
   Postgres and Redis too (7 s for those two on a small database). Undo: `PULSE_LOG_DRIVER=local`, then
   `make up`.

Set only step 4 and the driver runs without options: `json-file` then keeps every line
until the disk is full. Docker gives a container the options of `daemon.json` only when both name the
same driver. `make logs` works with any driver: for those that send lines away, Docker
keeps a copy of its own.

### Postgres's own log

`docker compose logs postgres` is plain text, and says which constraint refused a write, never the values:

```text
ERROR:  duplicate key value violates unique constraint "uq_monitor_name"
```

`compose.yaml` sets this. Postgres's defaults add the whole statement and the row, which can hold a password's hash
or a monitor's URL ([ADR 0017](adr/0017-json-logs-and-request-ids.md), amended 2026-12-25). On a managed Postgres,
set the same in its server parameters, for the whole server:

| Parameter | Value | Why |
| --- | --- | --- |
| `log_min_error_statement` | `panic` | no statement with a refused write |
| `log_error_verbosity` | `terse` | no `DETAIL` line: `Failing row contains (…)` |
| `log_destination` | `stderr` (the default) | the line above works for a plain-text log only: `csvlog` and `jsonlog` keep the `DETAIL`, so the row |
| `log_statement` | `none` (the default) | any other value logs statements that succeed |
| `log_min_duration_statement`, `log_min_duration_sample` | `-1` (the default) | slow queries are logged with their values |
| `log_transaction_sample_rate` | `0` (the default) | above it, sampled transactions are logged whole, with their values, whatever the other lines say |

The provider's own slow-query, audit or statement-insight features may copy statements too: check what each keeps.
To read what the server uses, with `psql` on that database: `SHOW log_min_error_statement;`.

To debug a refused write, use Pulse's log: an unexpected one is there with its traceback, under the request's id. That
traceback can hold the refused row, so treat it as sensitive. For a deadlock or a statement stopped by a timeout,
Postgres's log no longer has the statements either, though the error in Pulse's log can say `See server log for query
details`: the traceback shows which of Pulse's own statements it was. To see statements for a while in development, change the two values in `compose.yaml`, then `make up`; change them back
after.

### Following one request

Each request gets an id: the caller's `X-Request-ID` if it sent one of 1 to 64
characters from `[A-Za-z0-9._-]`, otherwise a new uuid4. It comes back in the
response's `X-Request-ID` header and is on every line the request causes,
including in the containers that run the tasks it queues. Here an incident opened by
hand queues an alert, and `deliveries` sends it under the same id:

```bash
curl -X POST localhost:8100/t/my-team/monitors/8/incidents/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H 'X-Request-ID: demo-incident-1' -d '{"cause": "planned work"}'
docker compose logs --no-log-prefix api worker deliveries | jq -R -c 'fromjson? | select(.request_id == "demo-incident-1")'
```

It prints the `request finished` line of `api` (`POST`, the path, `201`) and, for each
of the organization's destinations, a `delivery_sent` line of `deliveries`, with its
`task_id`.

A scheduled check was queued by the tick (`beat` sends it, `scheduler` runs it),
not by a request, so its lines have a `task_id` and no `request_id`. One
organization's lines, from the API, the worker, `deliveries` and the scheduler:

```bash
docker compose logs --no-log-prefix api worker deliveries scheduler | jq -R -c 'fromjson? | select(.organization_id == "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07")'
```

By `organization_id`, not by the slug: a purged organization hands its slug to a
new one once its hold is over, and a search by slug would mix the two.

### What is never logged

Query strings, request headers and request bodies: that is where tokens,
passwords, recovery proofs and keys travel. A recovery proof is printed once, in
the operator's terminal, and stored only as its sha256. The request line has the path
only. An API key is never logged, nor its hash: a line names a key by its id and
prefix. Monitors are
logged by id, and httpx's own line per outgoing request, which has the full URL,
is turned off. `tests/core/test_request_id.py` logs in and makes a request with a
token and a query string, then checks none of the three is in any line, and
`tests/apikeys/test_never_shown.py` makes, uses and revokes a key and checks it is
in no line and in no later answer.

Mail is logged by its `Message-ID`, the recipient's domain, its kind and the
relay's code: never the address, the subject, the body, the relay's login or its
password. The relay's own words are cut to 200 characters, with the recipient's
address and the login replaced by `[...]`. `tests/core/test_mail_smtp.py` sends,
is refused and fails to log in, and looks for each in every line.
