# Pulse

Pulse is an uptime monitor and status page. It checks HTTP services on a schedule,
records every result, opens and resolves incidents, sends alerts to each
organization's webhooks (signed), Slack channels and mailboxes, and serves a public
status page. Each customer is an organization with its own
Postgres schema, and its API is under `/t/<slug>/`.

Built with Django, PostgreSQL, Celery, Redis and Docker Compose.

How it fits together: [ARCHITECTURE.md](ARCHITECTURE.md) (C4 diagrams, data model,
request and task flows, the main decisions). Why it is built this way:
[docs/adr/](docs/adr/). How it was attacked and fixed: [SECURITY.md](SECURITY.md).
How much load it takes and what limits it: [LOADTEST.md](LOADTEST.md).
How to bring the data back from a backup: [docs/RESTORE.md](docs/RESTORE.md).
Designs decided and not built yet, each with its ADRs: [docs/design/](docs/design/).
Taking Pulse over, and what is left for its operators to decide:
[docs/HANDOVER.md](docs/HANDOVER.md).

## Prerequisites

- [Git](https://git-scm.com/)
- [Docker](https://docs.docker.com/get-docker/) Engine 25 or later with Docker Compose v2 (`docker version`,
  `docker compose version`). Older engines ignore the health checks' `start_interval`, so `up --wait` takes longer.
  A production host needs Engine 28.3.3 or later: on older engines, other machines can reach the ports Pulse
  publishes on the host's loopback (_Behind a TLS proxy_). Its Compose comes with the same Docker release or is
  newer: `compose.release.yaml` uses `!reset` and `!override` (tried on Compose 5.6.1 and CI's runner)
- Python 3, on the host: to generate the secret keys, to read the JSON answers in the examples, and for
  `make status`, `make demo-ready` and `make demo-alerts`. The app itself runs in Docker
- `make`, optional: shortcuts for the commands below (_Everyday commands_)

## Quick start

1. Clone the repo:

   ```bash
   git clone https://github.com/wbaghdadi20/pulse.git
   cd pulse
   ```

2. Create your local environment file:

   ```bash
   cp .env.example .env
   ```

3. Generate two secrets and paste them into `.env` as `DJANGO_SECRET_KEY` and
   `PULSE_JWT_SECRET` (run it twice; they must differ):

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(50))"
   ```

   Also change `POSTGRES_PASSWORD` to a password of your choice.
   `.env.example`'s `PULSE_SECRETS_KEY` works for development only; any other
   installation makes its own (_The secrets key_).

4. Create the network Pulse shares with the services it monitors, then build the
   image and create the database tables. This starts Postgres and Redis too:

   ```bash
   docker network create pulse-targets
   docker compose run --build --rm api python manage.py migrate_all
   ```

   `migrate_all` migrates the shared schema (`public`), then the template schema
   new organizations are copied from, then every organization (_Database_). It
   first checks every organization for what a migration would refuse
   (`make preflight`), and migrates nothing while one does.

   **A database from before organizations** (v0.1.0, or `main` before the Tenancy
   task) is recreated, not migrated: its monitors are in `public`, and
   `migrate_all` refuses it, naming `public.monitors`. This deletes all its data:

   ```bash
   docker compose down -v
   docker compose run --build --rm api python manage.py migrate_all
   ```

5. Start Pulse:

   ```bash
   docker compose up -d --wait
   ```

6. Start `shop`, a small service with its own database and Redis for Pulse to
   watch. It is a separate Compose project (see _shop_ below):

   ```bash
   docker compose -f shop/compose.yaml up --build -d --wait
   ```

7. Check it works:

   ```bash
   curl -i http://localhost:8100/ready
   ```

   Expected: `HTTP/1.1 200 OK` with
   `{"status":"ok","checks":{"database":"ok","redis":"ok"}}`.

8. Create your organization, sign up with its owner invitation, set up a second
   factor, and log in.
   Sign-up without an invitation is closed (`PULSE_SIGNUP=closed`, _Configuration_):
   as the operator, create the organization and its owner's invitation:

   ```bash
   MATCH='query=to:you@example.com subject:invited'
   BEFORE=$(curl -sG localhost:8025/api/v1/search --data-urlencode "$MATCH" \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["messages_count"])')
   make create-organization SLUG=my-team NAME="My team" OWNER=you@example.com
   ```

   `SLUG` is in every URL of the organization, `NAME` its name, `OWNER` the email
   you sign up with. Development sends mail to Mailpit (http://127.0.0.1:8025), so
   the last line it prints ends with `sent by mail`, and the invitation is the
   message to `you@example.com` there, with a link that ends in `#token=<token>`.
   `MATCH` and `BEFORE` count the invitations to that address already in Mailpit,
   so the new one can be told from any older one. Take its token into
   `INVITE_TOKEN`:

   ```bash
   for try in $(seq 20); do
     COUNT=$(curl -sG localhost:8025/api/v1/search --data-urlencode "$MATCH" \
       | python3 -c 'import sys, json; print(json.load(sys.stdin)["messages_count"])')
     [ "$COUNT" -gt "$BEFORE" ] && break
     sleep 0.5
   done
   if [ "$COUNT" -gt "$BEFORE" ]; then
     INVITE_TOKEN=$(curl -sG localhost:8025/view/latest.txt --data-urlencode "$MATCH" \
       | sed -n 's/.*#token=\([A-Za-z0-9_-]*\).*/\1/p')
   else
     INVITE_TOKEN=; echo 'No new invitation in Mailpit after 10 s: docker compose logs worker'
   fi
   ```

   `curl -sG` with `--data-urlencode` sends Mailpit the query in `MATCH`:
   `/api/v1/search` answers how many messages match it (`messages_count`), and
   `/view/latest.txt` the newest of them, as text; `sed` keeps the part of the
   link after `token=`. A worker sends the mail just after the command, so the loop
   asks every half second, for up to 10 s, until one more message matches than
   before, and only then takes the newest: an older invitation to the same address
   (from an organization dropped and created again, or a resend) is never taken.
   Past 10 s it says so, and `worker`'s logs say why (a failed send is tried again
   after 30 s).
   With mail off (`PULSE_EMAIL_HOST` blank), `make create-organization` prints the
   token itself as its last line instead: `INVITE_TOKEN=<that line>`. Undo:
   `make drop-unclaimed-organization SLUG=my-team CONFIRM=yes`. Then, as the owner,
   sign up with it and your own password, and log in. Everything except `/health`,
   `/ready`, `/ready/pipeline`, `/signup`, `/login`, `/login/mfa`,
   `/token/refresh`, `/password-reset`, `/password-reset/confirm`, the API
   documentation (`/docs`, `/schema`) and an organization's status page needs the
   access token:

   ```bash
   curl -X POST localhost:8100/signup -H 'Content-Type: application/json' \
     -d "{\"email\": \"you@example.com\", \"password\": \"a long passphrase\", \"invite_token\": \"$INVITE_TOKEN\"}"
   TOKEN=$(curl -s -X POST localhost:8100/login -H 'Content-Type: application/json' \
     -d '{"email": "you@example.com", "password": "a long passphrase"}' \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   ```

   The sign-up answers your account with its `organization`, whose
   `organization_id` is the organization's public id: keep it next to the slug
   (_API_, _Scripts_). The slug is in every URL of the organization and never
   changes: 3 to 40 lowercase letters, digits and single hyphens, starting with a
   letter. The `python3` line takes the login's access token into `TOKEN`.

   An owner changes nothing in the organization until their session has proven a
   second factor: until then every change, and the member list, invites, keys and
   destinations, answer 403 `mfa_enrollment_required` (_API_, _A second factor_). Set one up now, within 5 minutes of that login,
   since it needs a recent password, with an authenticator app (TOTP):

   ```bash
   SECRET=$(curl -s -X POST localhost:8100/me/mfa -H "Authorization: Bearer $TOKEN" \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["secret"])')
   echo "$SECRET"
   ```

   Type the printed secret into the app. Then set `CODE` to the 6 digits it shows
   and confirm:

   ```bash
   CODE=<the 6 digits the app shows>
   curl -s -X POST localhost:8100/me/mfa/confirm -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' -d "{\"code\": \"$CODE\"}" | python3 -m json.tool
   ```

   It answers `{"recovery_codes": [...]}`: ten codes, shown once, each working
   once in place of the app; keep them where the phone is not. In development,
   without an app at hand, the `api` container gives the code the app would show,
   from the secret, in place of the first line:
   `CODE=$(docker compose exec -T api python -c 'import pyotp, sys; print(pyotp.TOTP(sys.argv[1]).now())' "$SECRET")`.

   Then log in again, now with a code. The password answers 401
   `mfa_code_required` with a `challenge`, which `/login/mfa` takes with a code
   for the tokens. Each code works once, so wait for the app's next one:

   ```bash
   CHALLENGE=$(curl -s -X POST localhost:8100/login -H 'Content-Type: application/json' \
     -d '{"email": "you@example.com", "password": "a long passphrase"}' \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["challenge"])')
   CODE=<the next 6 digits the app shows>
   ANSWER=$(curl -s -X POST localhost:8100/login/mfa -H 'Content-Type: application/json' \
     -d "{\"challenge\": \"$CHALLENGE\", \"code\": \"$CODE\"}")
   TOKEN=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   REFRESH=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["refresh_token"])')
   ```

   `ANSWER` keeps the login's JSON; the two `python3` lines take the access token
   into `TOKEN` and the refresh token into `REFRESH`. This session has proven the
   factor, so it may act as the owner; for its first 5 minutes it may also take
   the actions that need a recent password, such as making the destination of
   step 9. After that, `POST /reauth` with the password and a code gives a new
   access token that may again (_API_, _A recent password_). The examples below
   assume `$TOKEN` is from such a login and use the organization `my-team`.

   The access token is valid for 15 minutes. Then refresh: the same three lines
   with `/token/refresh` and the refresh token instead of the challenge and code.
   It answers new tokens, and the old refresh token stops working, so `REFRESH`
   must be read again each time:

   ```bash
   ANSWER=$(curl -s -X POST localhost:8100/token/refresh -H 'Content-Type: application/json' \
     -d "{\"refresh_token\": \"$REFRESH\"}")
   TOKEN=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   REFRESH=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["refresh_token"])')
   ```

   The body is in double quotes so that the shell puts in `$REFRESH`; the `\"`
   are the JSON's own quotes. A refreshed token still acts as the owner, but never
   counts as a recent password. After 30 days, or a 401 from the refresh, log in
   again with the password and a code, as above.

   Or, instead of this step and the next, `make seed` creates two development
   organizations with their owners, `acme` (with an account for each kind of
   role, team `ERP`, the `shop` and `flaky` monitors and its destinations) and
   `globex`, and prints how to log in as each (_Shortcuts_). Its owners and admins
   have no second factor yet: each sets one up as above before changing anything.

9. Add a destination for the organization's alerts, then a monitor. An
   organization with no destination is not alerted (_Alert destinations_). This
   one mails you, in Mailpit; making it needs the recent password and code of
   step 8's login, so within its first 5 minutes:

   ```bash
   curl -X POST localhost:8100/t/my-team/destinations/ -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' -d '{"name": "My mail", "type": "email", "to": "you@example.com"}'
   ```

   It answers 201 with the destination, and Mailpit receives
   `[Pulse] test for destination My mail`: a new destination is tested once by
   itself. Later than 5 minutes it answers 403 `reauth_required`: `POST /reauth`
   with `{"password": ..., "code": ...}`, take the answer's `access_token` into
   `TOKEN`, and send it again. A webhook or a Slack channel is made the same way
   (_Alert destinations_, and _catcher: the alert inbox_ for one in development).
   Then the monitor, which checks `shop` every 10 seconds and is shown on the
   status page:

   ```bash
   curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"name": "shop", "url": "http://shop:8000/health", "team_id": null, "timeout_s": 5, "interval_s": 10, "is_public": true}'
   ```

   `url` is the address as Pulse's containers see it, so the service name
   `shop`, not `localhost`. `team_id` is required: `null` makes it the
   organization's own monitor, in no team (_Teams_ below). The fields and the other
   endpoints are at http://localhost:8100/docs (_API_).

10. Open the status page, which needs no login:

    ```bash
    curl -s localhost:8100/t/my-team/status | python3 -m json.tool
    ```

    `shop` is listed with `"state": "unknown"` until its first check has run, then
    `"up"`; `uptime_percent` is `null` until then too. The page is cached for 15
    seconds, so give it half a minute. In a browser, http://localhost:8100/t/my-team/status/live shows the same
    page and updates by itself.

11. Optional: watch it notice an outage. Stop `shop`, and about 30 seconds later
    (three failed checks) the status page says `"state": "down"` and Mailpit has
    the alert `[Pulse] my-team: shop is down`. Start it again, and after two
    passing checks the incident resolves and a second alert,
    `[Pulse] my-team: shop is up again`, carries the downtime:

    ```bash
    docker compose -f shop/compose.yaml stop shop
    docker compose -f shop/compose.yaml start shop
    ```

12. When you are done, log out. It ends this session: `$TOKEN` and `$REFRESH`
    stop working, and the next session starts with the login of step 8:

    ```bash
    curl -i -X POST localhost:8100/logout -H "Authorization: Bearer $TOKEN"
    ```

    Expected: `HTTP/1.1 204 No Content`. `-i` prints the status line, since a 204
    has no body.

## Services and ports

| Service    | Description           | URL / port on your machine                 |
| ---------- | --------------------- | ------------------------------------------ |
| `api`      | Django app            | http://localhost:8100 (bound to 127.0.0.1 only) |
| `postgres` | PostgreSQL 16         | `localhost:5433` (bound to 127.0.0.1 only) |
| `flaky`    | test target (FastAPI); profile `demo`, development only | http://localhost:8200 |
| `redis`    | Celery's queue (db 0), status page cache, check locks and rate limit counters (db 1); kept in the `redisdata` volume | not published |
| `worker`   | Celery worker: runs the checks, the periodic jobs (the hourly roll-up, the nightly clean-ups and the purge) and the mail that is not an alert (invitations, password resets, password and second-factor notices) | no port |
| `deliveries` | Celery worker on the queue `deliveries`: sends each delivery to its destination (_Alert destinations_) | no port |
| `scheduler` | Celery worker on the queue `scheduler`: runs the tick, which queues the checks that are due | no port |
| `beat`     | Celery beat: the clock; sends the tick every 10 s, the delivery sweep every minute and the periodic jobs at their times | no port |
| `catcher`  | alert inbox (FastAPI); profile `demo`, development only | http://localhost:8400 |
| `mailpit`  | catches every mail Pulse sends (_Sending mail_); profile `demo`, development only | http://127.0.0.1:8025 (bound to 127.0.0.1 only); its SMTP port, 1025, not published |
| `backup`   | dumps the database at 02:00 UTC into the `backups` volume; unhealthy while dumps fail (_Backups_) | no port |
| `proxy`    | Caddy, the optional TLS proxy of a release host; profile `proxy`, never in development (_The shipped proxy_) | ports 80 and 443 on every address of the host (`PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT`) |

Host ports 8100 / 8200 / 8400 / 5433 are used instead of 8000 / 5432 so Pulse can run
alongside other local stacks. The `shop` target is a separate Compose project
(`shop/compose.yaml`) on http://localhost:8300.

`catcher`, `flaky` and `mailpit` are in the Compose profile `demo`: they start only
when it is asked for. `.env.example` asks for it (`COMPOSE_PROFILES=demo`), and so does every
`make` target of the development stack, whatever `.env` says. A production `.env`
never has it, so a production host neither builds nor starts them.

Every Pulse service (`api`, `worker`, `deliveries`, `scheduler`, `beat`, `redis`, `postgres`, `backup`) has
`restart: unless-stopped`: Docker starts it again after a crash or a reboot, and
leaves it stopped after `docker compose stop` or `make down` (_Health and readiness_).

## Everyday commands

Typed in the repository's root folder. `{a|b|c}` means "one of these": type one
name, without the braces. `<...>` is something you fill in.

| Command                                              | What it does                                     |
| ---------------------------------------------------- | ------------------------------------------------ |
| `docker compose up --build -d --wait --wait-timeout 180` | Build and start everything in the background, and return once every service is healthy; fail if one is not within 180 s |
| `docker compose ps`                                  | Show running services and their health           |
| `docker compose logs -f {api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Follow one service's logs (Ctrl+C stops following). `api`: requests. `worker`: checks as they run, and mail that is not an alert. `deliveries`: each attempt to a destination. `scheduler`: each tick |
| `docker compose exec {api\|worker\|deliveries\|scheduler\|beat} python manage.py <command>` | Run a Django management command inside a running container. The five run the same code, so any of them works |
| `docker compose restart {api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Stop and start one service              |
| `docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'` | Open `psql` on Pulse's database (`\q` leaves) |
| `docker compose -f shop/compose.yaml {stop\|start} {shop\|shop-db\|shop-redis}` | Stop or start one part of the `shop` target, a separate Compose project |
| `docker compose down`                                | Stop everything (database data is kept)          |
| `docker compose down -v`                             | Stop everything **and delete the database data** |

`exec` runs a command in a container that is already running. `run --rm` starts a
new one for the command and removes it afterwards, which is what the Quick start
uses for `migrate_all` before anything is up.

### Shortcuts

The `Makefile` wraps the commands typed most. It is optional: each target prints
the commands it runs, and they are the ones in the table above and in
[LOADTEST.md](LOADTEST.md); `status`, `demo-ready` and `demo-alerts` print only
their result. `make` alone lists the targets. A value is given as
`NAME=value` after the target.

With `PULSE_VERSION` set, exported or in `.env`, as on a host that runs a release
(_Running one_), every target that drives Pulse's stack runs
`docker compose -f compose.yaml -f compose.release.yaml` instead, on the released
images, and leaves `shop` alone: `make up`, `down`, `migrate`, `deploy-check`,
`deployed`, `preflight`, `releases`, `logs`, `end-sessions`, `reencrypt-secrets`,
`check-secrets`, `operator-log`, `recovery-proof`, `recovery-proof-end`,
`mfa-reset`, `create-organization`, `resend-owner-invite`,
`drop-unclaimed-organization`, `send-test-email`, `purge`, `purge-dry-run`,
`hold-slug`, `slug-holds`, and the backup, off-site copy and restore targets. The
development targets (`seed`, `test`, `openapi`, `release-check`, `psql`,
`explain`, `rollup`, the load test's and the demo's) keep development's files; on a
release host `demo-break` and `demo-fix` do nothing, since there is no `shop`, and
`migrate-orgs-back` refuses.

| Shortcut | What it does |
| --- | --- |
| `make help` | Lists every target with its one-line help, as `make` alone does |
| `make up` | Creates the `pulse-targets` network if it is missing, applies migrations, then builds and starts Pulse and `shop`, and waits up to 180 s for every service to be healthy. In development it starts `catcher`, `flaky` and `mailpit` too (profile `demo`). Needs `.env` (Quick start, steps 2 and 3) |
| `make down` | Stops Pulse and `shop`. Database and Redis data are kept |
| `make deploy-check` | On a production host, after editing `.env` and before `make up`: first refuses an `.env` or `.env.backup` other accounts can read or change (`.env has mode 644, so other accounts can read or change it: chmod 600 .env`), before any Docker command; then Django's deployment checklist (`manage.py check --deploy --fail-level WARNING`) in a new `api` container. It prints `System check identified no issues (2 silenced).` when `.env` is fit for production. On a development `.env` it fails (`DEBUG` is on). Reads only |
| `make deployed` | For `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup`: the image each container runs and that image's digest in the registry, read with `docker inspect`, to compare with the release notes' _Images_ (docs/DEPLOY.md, _Running one_, step 6). An image built on the host has no digest and says so; a service with no container says `not running`. Reads only |
| `make migrate` | `manage.py migrate_all` in the running `api` container: first the checks of `make preflight`, in every organization, and nothing migrated while one refuses; then the shared schema `public`, then the template schema new organizations are copied from, then every organization, oldest first. It stops at the first schema that fails and names it |
| `make preflight` | `manage.py migrate_all --preflight` in a new `api` container, of the code checked out (or, with `PULSE_VERSION` set, of that release's image): lists every monitor of every organization that one of its migrations would refuse, by organization slug and monitor id, and migrates nothing. It prints `Nothing to refuse in <n> organizations.` when there is none, and ends with `this version needs a planned stop` when a migration of it cannot run under the version before (_A planned stop_). Run it before starting new code (_Running one_); `migrate_all` runs the same first and migrates nothing while one is listed (_Troubleshooting_) |
| `make releases` | `manage.py schema_releases` in a new `api` container: one line per schema (`public`, the template, every organization) with the release whose `migrate_all` last finished it and its state, `ready` or `migrating` (a run that is going on, or that stopped there). It changes nothing, and ends with an error naming how many are not `ready` at the release that runs (_Running one_) |
| `make migrate-orgs-back TO=<migration>` | With every process stopped (`make down` first), `manage.py migrate orgs <TO>` in a one-off `api` container: undoes **every** migration of `orgs` after `TO`, in development only, while writing a new one. Going back before `orgs.0007` also drops roles, invites, schema releases, the operator log, and deletion and purge records, so it is never a way back for a release, which restores a backup instead ([docs/RESTORE.md](docs/RESTORE.md)): with `PULSE_VERSION` set it refuses and runs nothing. Undo: `make up` |
| `make seed` | `manage.py seed_demo`: the organizations `acme` and `globex`, an owner in each (`owner@acme.test`, `owner@globex.test`), and in `acme` one account per kind of role, to try each by hand: `admin@acme.test` (admin), `lead@acme.test` (lead of team `ERP`), `dev@acme.test` (member of `ERP`) and `member@acme.test` (in no team); it prints every password. In `acme` too: the `shop` and `shop deep` monitors, public and in no team, and `flaky` (`http://flaky:8000/`), private, in `ERP`, with `dev@acme.test` as its contact. In each organization, three destinations: the webhook `general` into the catcher's inbox `<slug>-general`, the Slack channel `chat` into `slack-<slug>chat`, and, while mail is on, the mailbox `on-call` (`oncall@<slug>.test`, in Mailpit). Running it again adds nothing. Development only: the passwords are in the code, so it refuses to run unless `DJANGO_DEBUG` is `true` |
| `make test` | All tests, in parallel. One file: `make test ARGS=tests/monitors/test_retention.py` |
| `make openapi` | Writes `docs/openapi.yaml` from the code, after changing an endpoint (_API documentation_). Fails, naming the view, on any schema warning |
| `make release-check TAG=v0.2.0` | Before tagging: whether the tag is `v` + `info.version` of `docs/openapi.yaml`, the release workflow's check (_Releases_) |
| `make end-sessions OPERATOR=<your name>` | `manage.py end_sessions` in the running `api` container: ends every open session and prints how many. Everyone logs in again; there is no undo. It writes `sessions.ended` to the operator log with your name (without `OPERATOR`, your login) and your login (_What is recorded_). When to run it: [SECURITY.md](SECURITY.md), _8. Using a stolen token_, and after a full restore ([docs/RESTORE.md](docs/RESTORE.md), A7). Run twice, the second ends nothing |
| `make reencrypt-secrets OPERATOR=<your name>` | `manage.py reencrypt_secrets` in a new `api` container: after a key change, seals every secret again with `PULSE_SECRETS_KEY` (_The secrets key_). Safe to run again |
| `make check-secrets` | `manage.py check_secrets` in a new `api` container: opens every secret with the configured keys and prints `public: ok <n>, failing <n>`, the same line per organization (by public id), then `total: ok <n>, failing <n>`; fails when one does not open. Reads only |
| `make operator-log` | `manage.py operator_log` in the running `api` container: prints the operator log, oldest first, one event a line: the time (UTC), the action, the organization's slug (or `-`), `actor=` and `ran_by=`, the request id and what changed as JSON. `ORG=<slug>` keeps one organization's, a deleted one's too; `SINCE=<YYYY-MM-DD>` those from that day on: `make operator-log ORG=acme SINCE=2026-12-01`. Reads only |
| `make create-organization SLUG=<slug> NAME=<name> OWNER=<email> OPERATOR=<your name>` | `manage.py create_organization` in the running `api` container: creates a customer organization with no member and an invitation for its first owner, valid 7 days, and prints its public id, then the invitation's token, shown once, alone on the last line; when Pulse sends mail, it mails the invitation to the owner instead and prints no token (_Onboarding a customer organization_). `SLUG`, `NAME` and `OWNER` count only when typed on the command line. Writes `organization.created` and `owner_invite.issued` to the operator log. **Undo, until someone joins: `make drop-unclaimed-organization SLUG=<slug> CONFIRM=yes OPERATOR=<your name>`** |
| `make resend-owner-invite SLUG=<slug> OPERATOR=<your name>` | `manage.py resend_owner_invite`: for an organization nobody has joined yet, ends its owner invitation, expired or not, and prints a new one for the same email (mails it, when Pulse sends mail). Refused once someone joined: the owner invites people then. No undo needed: the old token already works no more |
| `make drop-unclaimed-organization SLUG=<slug> OPERATOR=<your name>` | `manage.py drop_unclaimed_organization`: says what dropping an organization nobody ever joined removes (its schema, its invitations, its row), and changes nothing. With `CONFIRM=yes`, drops it, writes `organization.dropped_unclaimed` to the operator log, and says to wait 5 minutes before creating the slug again. Refused for an organization anyone has joined; refused, changing nothing, while `make migrate` migrates it (run it again). **Undo: `make create-organization` again; a new token goes to the owner** |
| `make recovery-proof EMAIL=<email> OPERATOR=<your name>` | `manage.py issue_recovery_proof` in the running `api` container: for someone kept out by wrong passwords on their email, once you have checked it is them, prints a proof that lets one login with their password past the email's count, within 15 minutes, for at most 3 passwords (_Letting someone in during a password flood_). It ends their earlier proof, and writes `recovery.issued` to the operator log (`recovery-proof-end`: `recovery.ended`, when it ended one). `EMAIL` and `OPERATOR` count only when typed on the command line. **Undo: `make recovery-proof-end EMAIL=<email> OPERATOR=<your name>`** |
| `make recovery-proof-end EMAIL=<email> OPERATOR=<your name>` | Ends the live recovery proof of that account and prints how many it ended (0 or 1). Run twice, the second ends nothing. **No undo: an ended proof stays ended; issue a new one with `make recovery-proof EMAIL=<email> OPERATOR=<your name>`** |
| `make mfa-reset EMAIL=<email> OPERATOR=<your name>` | `manage.py reset_mfa` in the running `api` container: for someone who lost their second factor and its recovery codes, once acksession has checked it is them, deletes the factor and the codes, ends every session of the account, writes `mfa.reset` to the operator log and `mfa_reset_by_operator` to their activity, and mails them; prints `Second factor reset for <email>; sessions ended: <n>` (_Resetting someone's second factor_). Refused, changing nothing, for an unknown email and for an account with no factor. `EMAIL` and `OPERATOR` count only when typed on the command line. **No undo: the person sets up a new factor** |
| `make send-test-email TO=<address>` | `manage.py send_test_email --to <address>` in the running `api` container: sends one message, `[Pulse] test`, through the relay `PULSE_EMAIL_*` name, now, and prints `relay answered <code> <text>` and its `Message-ID`; on a refusal, or a relay it cannot reach or secure, it ends naming it (_Sending mail_). `TO` counts only when typed on the command line. Records nothing and is outside the mail limits. No undo: the message is sent |
| `make logs SERVICE={api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Follows one service's log. Without `SERVICE`, `api` |
| `make psql` | Opens `psql` on Pulse's database. Another one: `make psql DB=pulse_loadtest` |
| `make explain ORG=<slug> MONITOR=<id> DAYS={7\|30\|90}` | `EXPLAIN (ANALYZE, BUFFERS)` of the uptime query over raw checks (`monitors/uptime.py`) in that organization's schema, read from `organizations` by slug (`ORG` defaults to `acme`; an unknown one ends with `relation "checks" does not exist`): how Postgres runs it, how long it took and how many pages it read. Over 7 days it is the whole uptime query; over 30 and 90, once the hourly roll-up has reached into the window, the API reads the hourly sums and runs this query only on the checks since (_Data retention_). On the data `seed_checks` adds to `acme`: `make explain ORG=acme MONITOR=<a seed-N id> DAYS=30`. On the load test's: `make explain DB=pulse_loadtest ORG=loadtest MONITOR=<id> DAYS=30` |
| `make status` | Prints the state (`up`, `degraded`, `maintenance`, `down` or `unknown`) and the name of each monitor on `acme`'s status page. Another organization: `make status ORG=my-team` |
| `make rollup` | Queues the hourly roll-up of checks now (_Data retention_) |
| `make purge-dry-run` | `manage.py purge_dry_run` in the running `worker` container: one line per organization, monitor or destination past its `purge_after` and per slug past its hold, what the purge would do and the rows it would remove or strip. Reads only, takes no lock (_The purge_) |
| `make purge` | `manage.py purge` in the running `worker` container: purges now what is past its `purge_after` and releases the slugs past their hold, as the night's run does, and prints the summary. No undo: restore from a backup ([docs/RESTORE.md](docs/RESTORE.md)). Run twice, the second purges nothing more |
| `make hold-slug SLUG=<slug> REASON="<why>" OPERATOR=<your name>` | `manage.py hold_slug` in the running `api` container: holds the slug for ever on the organization that has it, whatever its state, so that no one else gets it after its purge, and writes `slug.held` to the operator log (_Deleting and restoring an organization_). `SLUG` and `REASON` count only when typed on the command line. Refused, changing nothing, for a malformed or reserved slug and for one no organization has. **No undo: lifting a hold is not built** |
| `make slug-holds` | `manage.py slug_holds` in the running `api` container: one line per slug held and not released, with its public id, its organization's state (`active`, `deleted`, `purged`) and `for ever` or until when. Reads only |
| `make backup` | One dump of the whole database now, into the `backups` volume (_Backups_) |
| `make backups` | Lists the dumps, oldest first, with their time and size |
| `make backup-export DIR=<folder>` | Copies the dumps the folder lacks into it, each mode 0600 and owned by the folder's owner: the folder a copy elsewhere is made from |
| `make backup-offsite-init` | Makes the off-site repository named in `.env.backup`, once (_The off-site copy_) |
| `make backups-offsite` | Lists the dumps off-site, oldest first, with their time and size |
| `make backup-offsite-fetch FILE={<dump>\|latest}` | Brings one dump back from off-site into the `backups` volume ([docs/RESTORE.md](docs/RESTORE.md)) |
| `make backup-offsite-check` | Checks the off-site repository's structure, as each copy does ([DEBUGGING.md](DEBUGGING.md)) |
| `make backup-offsite-unlock` | Removes the off-site locks a stopped `restic` left ([DEBUGGING.md](DEBUGGING.md)) |
| `make backup-import FILE=<path of a .dump>` | Copies one dump of this database from elsewhere into the `backups` volume, after a lost disk ([docs/RESTORE.md](docs/RESTORE.md), A2) |
| `make restore-check FILE=<dump>` | Restores a dump into a new database, `pulse_restore_check`, prints every organization in it (schema, slug and public id) and the rows of every table next to Pulse's, then opens every secret it holds with `.env`'s `PULSE_SECRETS_KEY` in a new `api` container (`manage.py check_secrets`: `public: ok <n>, failing <n>`, the same line per organization (by public id), then `total: ok <n>, failing <n>`), and drops it again whatever that step answered. Fails when a secret does not open. Pulse is not touched |
| `make restore FILE=<dump>`, `make restore-undo`, `make restore-done` | The whole database from a dump, with Pulse stopped: [docs/RESTORE.md](docs/RESTORE.md), A. The undo and the drop of the old database say what they would do, and do it with `CONFIRM=yes`. **Undo: `make restore-undo CONFIRM=yes`** until `make restore-done CONFIRM=yes` |
| `make restore-clear-redis` | After `make restore`, before `make up`: stops `api`, `worker`, `deliveries`, `scheduler` and `beat` and empties the Redis databases of `CELERY_BROKER_URL` and `PULSE_REDIS_URL` (0 and 1: the task queue, the cache and the locks), so nothing from after the dump reaches the restored data ([docs/RESTORE.md](docs/RESTORE.md), A6) |
| `make restore-tenant FILE=<dump> ORG_ID=<public id>` | Prints the plan for restoring one organization whose schema is gone into the running database, its conflicts included, and changes nothing. With `CONFIRM=yes`, applies it: [docs/RESTORE.md](docs/RESTORE.md), B. Applied, it and its undo each write an event to the operator log with `OPERATOR=<your name>` (without it, your login). **Undo: `make restore-tenant-undo ORG_ID=<public id> CONFIRM=yes`** |
| `make demo-ready` | Checks what an outage demo needs: Pulse, not in load-test mode, `worker`, `deliveries`, `scheduler` and `beat`, the three `shop` containers, the catcher, Mailpit, every monitor on `acme`'s status page up (`make seed` puts them there). Each line is `ok`, or `FAIL` with the command that fixes it |
| `make demo-break` | Stops `shop-redis`. The deep monitor on `shop` fails while the shallow one stays up (_shop_). **Undo: `make demo-fix`** |
| `make demo-fix` | Starts `shop-redis` again |
| `make demo-watch` | Follows the logs of `worker` and `deliveries`, showing only failed checks and deliveries sent or failed. Ctrl+C stops it |
| `make demo-alerts` | Lists what the catcher's inboxes received, newest first: for a webhook the time, inbox, event, monitor, `incident_state` and the start of the signature; for a Slack message the time, inbox and its line |
| `make loadtest-up`, `make loadtest-seed`, `make loadtest`, `make loadtest-down` | The load test, in that order: [LOADTEST.md](LOADTEST.md), _Running it_. The seed puts everything in one organization, `loadtest`, and the users call `/t/loadtest/...`. **`make loadtest-up` stops the checks until `make loadtest-down`** |
| `make loadtest-compare BASE=main HEAD=HEAD` | The same load against two commits, five runs each, alternating, in Compose projects of their own: [LOADTEST.md](LOADTEST.md), _Comparing two commits_. The results go to `loadtest/results/`. **If it stopped halfway: `make loadtest-compare-continue RESULTS=<its file>`, or undo with `make loadtest-compare-down`** |
| `make loadtest-compare-prepare`, `make loadtest-compare-run RESULTS=<file>`, `make loadtest-compare-report RESULTS=<file>` | The parts of `loadtest-compare`, one at a time: build both commits and seed a database for each without measuring; only the next run; every run and each side's mean, min and max ([LOADTEST.md](LOADTEST.md), _Comparing two commits_) |

### Onboarding a customer organization

The operator creates each customer's organization and invites its first owner, who
sets their own password; the owner then invites everyone else (_People_). Each step
is typed on the host, in the checkout Pulse runs from, except the 4th, which the
owner does ([ADR 0049](docs/adr/0049-closed-signup-and-operator-created-organizations.md)).

1. Create it, with the slug the customer will see in every URL (it never changes),
   its name, and the owner's email:
   `make create-organization SLUG=globex NAME="Globex" OWNER=carol@globex.test OPERATOR="Ops Dan"`.
   `SLUG`, `NAME` and `OWNER` are the organization's; `OPERATOR` names you in the
   operator log (without it, your login). It prints
   `Organization globex created, public id <uuid>.`, then
   `Owner invitation for carol@globex.test, valid until <YYYY-MM-DD HH:MM> UTC, shown once:`
   and the token on the last line: copy it now, Pulse keeps only its hash. When
   Pulse sends mail (`PULSE_EMAIL_HOST`, _Configuration_), the second line ends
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
   Then they invite their colleagues (_People_). No undo: the owner is the owner.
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
email's count ([ADR 0016](docs/adr/0016-rate-limiting.md), amended 2026-12-10).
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
   know (_API_, _Sessions_).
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
([ADR 0056](docs/adr/0056-mfa.md)). The reset is what someone holding only the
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
   (`POST /me/mfa`, then `POST /me/mfa/confirm`, _A second factor_): as an owner
   or admin, every change is refused until they do. When Pulse sends mail, they
   also get `[Pulse] The second factor of your account was reset`; if they did not
   ask for it, they tell acksession, and their password is changed too
   (`POST /password-reset`).

Where each record lives: the operator log keeps `mfa.reset` with your `OPERATOR`
and login; the person's activity keeps `mfa_reset_by_operator` for 90 days
(_Data retention_). No record holds the factor's secret or a recovery code.

## API

Built with Django REST framework. Every endpoint is described in the OpenAPI
schema, with its fields and limits, its answers and errors, and examples:

- http://localhost:8100/docs, to read it and try calls (_API documentation_
  below);
- [`docs/openapi.yaml`](docs/openapi.yaml), the same schema committed with the
  code, to read without running Pulse or to generate a client.

What holds for every endpoint is written once, at the top of `/docs`: the order
in which a `/t/<slug>/` URL answers, the error shapes, the rate limits and the
request ids. This section is only how to make a first call.

**Getting started**: _Quick start_ above, steps 8 to 12, signs up, sets up a
second factor, logs in, adds a destination and a monitor, reads the status page
and logs out.

**Authentication.** `/health`, `/ready`, `/ready/pipeline`, `/signup`, `/login`,
`/login/mfa`, `/token/refresh`, `/password-reset`, `/password-reset/confirm`, the
status API and the docs (`/docs`, `/schema`) need no token. Everything else needs
`Authorization: Bearer <token>`, with the `access_token` that `POST /login` (or,
with a second factor, `POST /login/mfa`) answers, valid for 15 minutes; without it, or with an expired one, or one whose
session has ended, the answer is 401. A script uses an API key in its place,
under `/t/<slug>/` only (_API keys_, below). In DRF terms, FastAPI's `get_current_user`
dependency is an authentication class (`accounts.authentication.JWTAuthentication`)
plus `IsAuthenticated` as the default permission
([ADR 0013](docs/adr/0013-authentication.md)).

**Sessions.** A login is a session of 30 days, fixed: `POST /login` answers
`{"access_token", "token_type": "Bearer", "expires_in": 900, "refresh_token",
"refresh_expires_in": 2592000}`. Before the access token expires,
`POST /token/refresh` with `{"refresh_token": ...}` answers the same body with new
tokens, and the refresh token sent stops working. However often it is refreshed,
the session ends 30 days after the login; `refresh_expires_in` counts down to it
([ADR 0030](docs/adr/0030-sessions.md)).

- **Refresh one at a time, and keep only the newest refresh token.** A refresh
  token sent a second time ends its session (it is taken for a stolen copy), and
  every token of that session then answers 401. So does a client that refreshes
  twice at once, or that loses a refresh's answer and tries again with the old
  token: it must log in again.
- **Logging out, and your sessions.** `POST /logout` ends the session of the
  access token sent; `POST /logout/all` ends every session of yours, this one
  included. `GET /me/sessions` lists the open ones: one per login, labelled with
  the User-Agent it was sent with, `current` for this token's. `DELETE
  /me/sessions/<id>` ends one, which is how a lost laptop is cut off from your
  phone. An id that is unknown, already ended or someone else's is the same 404.
  An ended session's access and refresh tokens answer 401 from their next
  request. Each of the three writes a `logout` account event. `POST /logout/all`
  and ending a session other than the current one need a recent password (next
  point): a token from a refresh cannot end your other sessions, so a stolen
  session cannot end your new login, while your new login can end it.
- **A recent password.** Some actions need your password typed in the last 5
  minutes: `POST /logout/all`, ending another of your sessions, setting up,
  moving, removing or renewing the recovery codes of your second factor
  (`/me/mfa`, _A second factor_ below), inviting an admin or resending an admin's
  invite, promoting or demoting one, handing over ownership (_People_ below),
  deleting and restoring an organization (_Deleting and restoring an
  organization_), and making, deleting or restoring a destination, giving one a
  new `url` or `to`, or switching an inactive one back on (_Alert
  destinations_). A password login allows them
  for 5 minutes. A token from `/token/refresh` never does, however soon after the
  login. Without one, the answer is 403
  `{"detail": "Confirm your password.", "code": "reauth_required"}`; then
  `POST /reauth` with `{"password": ...}` answers a new access token of the same
  session that allows them for 5 minutes (a wrong password is 403
  `{"detail": "Wrong password.", "code": "invalid_password"}`), and you send the
  action again with it. For `DELETE /me/sessions/<id>` the check comes before
  the lookup: without a recent password any other id is that 403, with one the
  404 above. Each confirmation writes a `reauth` account event, each wrong
  password a `reauth_failed` one.
  [ADR 0030](docs/adr/0030-sessions.md).
- **Your activity.** `GET /me/activity` lists your account events, newest first,
  20 a page by default and at most 100 (`?limit`, `?offset`): `login`,
  `login_failed` (a wrong password on `/login` for your email), `logout`,
  `refresh_reused` (a refresh token sent twice, which ended its session),
  `reauth` and `reauth_failed` (a wrong password on `/reauth`, from one of your
  sessions), `recovery_issued` (the operator issued a recovery proof for your
  email), `recovery_login` (a login with it, right after its `login`),
  `password_reset` (a new password set with a mailed link), and for a second
  factor `mfa_enrolled`, `mfa_replaced` (moved to a new phone), `mfa_removed`,
  `mfa_code_required` (the right password on `/login`, waiting for a code),
  `mfa_code_failed` (a wrong code), `mfa_recovery_code_used`,
  `mfa_recovery_codes_replaced` and `mfa_reset_by_operator` (the operator reset
  your second factor and ended every session). Each carries the address and the
  request id, whichever organization you were in, except the two the operator's
  commands write (`recovery_issued` and `mfa_reset_by_operator`), which have
  neither. An email without an account records nothing. Events are kept 90
  days. Any token of yours can read it, so someone holding a stolen session sees
  your addresses until you end it.
- **At most 10 sessions a person, besides those in use, and never more than 20.**
  An 11th login ends the session unused longest (the oldest `last_used_at`, which
  a login, a refresh and `/reauth` set), rather than being refused. A session used
  within one access token's lifetime (`PULSE_JWT_TTL_SECONDS`) is spared, since
  its access token may still be in use, until the person has 20 open sessions:
  logins close together, such as a script's, can keep more than 10 open. A
  session left alone for longer than that lifetime can still be ended by others'
  logins. An ended session's tokens answer 401, and the api logs
  `session ended by the limit of 10` at INFO with the user id and session id.
  [ADR 0030](docs/adr/0030-sessions.md).
- **Kept out by someone else's wrong passwords.** With a `recovery_proof` the
  operator issued, `POST /login` with your email and password skips the email's
  count once (_Letting someone in during a password flood_). The limit per address
  and the password check stay.
- **After a leaked `PULSE_JWT_SECRET`, or a suspected theft of tokens**: the steps
  are in [SECURITY.md](SECURITY.md), _8. Using a stolen token_ (`make end-sessions`).

**Resetting a forgotten password** (only while Pulse sends mail, _Sending mail_;
otherwise both routes answer 404 and the operator's recovery proof is the way back,
_Letting someone in during a password flood_). `POST /password-reset` with
`{"email": ...}` answers 202 `{"detail": "If an account exists, a mail was sent."}`
whatever the email, and mails a link to the account's address, if it has one that
can log in: `<PULSE_PUBLIC_URL>/password-reset#token=<token>`. There is no web page
behind it yet: send the part after `token=` with the new password to
`POST /password-reset/confirm` (`{"token": ..., "password": ...}`), which answers
204. The link works once, for 30 minutes (`PULSE_PASSWORD_RESET_LINK_MINUTES`), and only the newest one works; the
password follows the rules of sign-up. Every session of the account then ends, on
every device, and a mail says the password changed. At most 3 requests an hour for
one email (`PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR`); over that the answer is still 202 and no mail goes
([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)).

**A second factor** ([ADR 0056](docs/adr/0056-mfa.md)). Anyone may add an
authenticator app (TOTP: 30-second codes of 6 digits) to their account. Owners and
admins need one: inside an organization they change nothing until their session
has proven it (_Roles_).

- **Setting it up.** `POST /me/mfa` (with a recent password) answers
  `{"secret", "otpauth_uri"}` once: show the URI as a QR code, or type the secret
  into the app. Then `POST /me/mfa/confirm` with `{"code": "<the 6 digits the app
  shows>"}` answers `{"recovery_codes": [...]}`: ten codes, shown once, each
  working once in place of the app. Keep them where the phone is not. Asking
  `POST /me/mfa` again before confirming gives a new secret. The session that
  confirmed counts as having proven the factor.
- **Logging in.** Once a factor is set up, `POST /login` with the right password
  answers 401 `{"detail", "code": "mfa_code_required", "challenge"}`. Send
  `POST /login/mfa` with `{"challenge": ..., "code": ...}` within 5 minutes for the
  tokens. A wrong code answers 401 `invalid_mfa_code` and the challenge still
  works; 401 `mfa_challenge_expired` means log in again. A password reset keeps the
  factor.
- **A recent code.** Once a factor is set up, every action that needs a recent
  password (above) needs a code typed for the same token in the same 5 minutes:
  `POST /reauth` with `{"password": ..., "code": ...}`, where `code` is the app's 6
  digits or a recovery code (its dashes, spaces and case do not matter). Without
  `code` the answer is 400 on `code`; a wrong one is 403 `invalid_mfa_code`. A
  right code also proves the factor for the session.
- **A new phone.** The same two steps with a factor already set up, after `POST
  /reauth` with the password and a code from the old phone or a recovery code:
  `POST /me/mfa` answers the new secret, and the old factor and its recovery codes
  keep working until `POST /me/mfa/confirm` takes a code from the new app. Then
  the old ones stop, ten new recovery codes are answered, the account is mailed,
  and your other sessions confirm with a code of the new one before acting as an
  owner or admin or taking an action that needs a recent password. The confirm
  needs the recent password and code too: past 5 minutes, `POST /reauth` again
  with the old phone or a recovery code, or the answer is 403 `reauth_required`.
  Owners and admins too: this needs no one else.
- **New recovery codes.** `POST /me/mfa/recovery-codes` (recent password and code)
  answers ten new ones; the old ones stop working.
- **Removing it.** `DELETE /me/mfa` (recent password and code) deletes the factor
  and its codes and ends every other session of yours. An owner or admin of any
  organization cannot: 409 `mfa_required_for_role`.
- **Lost the phone and the recovery codes.** With a recovery code left, move the
  factor to a new phone yourself (above). With none, nothing you can do yourself gets
  around the factor: ask whoever runs Pulse for you. Once they have checked it is
  you, they reset it (_Resetting someone's second factor_): every session ends,
  your password alone logs you in, and you set up a new factor.
- **Notices.** When Pulse sends mail, the account is mailed each time a factor is
  set up, moved to a new phone, removed or reset by the operator, and each time a
  recovery code is used:
  what happened and when, never a code.
- **Wrong codes** are counted per account, by every route together:
  `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR` (10) an hour, then 429 until the hour ends,
  even for the right code. Without Redis, `/me/mfa/confirm` and `/login/mfa`
  answer 503.

**A minimal request**, with `$TOKEN` from _Quick start_ and the organization
`my-team`:

```bash
curl -s localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

It answers `{"count": 1, "next": null, "previous": null, "results": [...]}`, the
organization's monitors.

**A monitor's URL is not a secret.** Every member of the organization can read
it. A user name or password before the host (`https://user:password@host/`)
answers 400 on `url`, on create and on a change; a token in the query string,
which cannot be told from an ordinary parameter, must not be put there either. A
target that can only be checked with credentials cannot be monitored yet
([SECURITY.md](SECURITY.md), _Secrets_).

**Scripts.** A script that keeps a slug should keep the organization's public id
with it, the `organization_id` of `GET /me/organizations` or `GET /t/<slug>/`, and
compare the one `GET /t/<slug>/` answers with it before it acts. The public id is
never given to another organization; the slug of an organization that was
purged may be, once its hold of `PULSE_SLUG_REUSE_DAYS` is over (_The purge_), and a script holding only the slug would then act
on the new one ([ADR 0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md)). Request bodies are JSON (`-H 'Content-Type: application/json'`);
a form, which is what `curl -d` sends without that header, answers 415.

With `DJANGO_DEBUG=true` (development), an unknown path, a refused request such as
a host not allowed, and an unhandled error answer Django's HTML debug pages
instead of JSON ([ADR 0002](docs/adr/0002-layering.md)).

### Compatibility

What a client may rely on, from one release to the next
([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)):

- **Within a version line, changes are additive**: new endpoints, new optional
  request fields, new fields in answers, new error answers for input that was not
  accepted before. A client ignores fields it does not know; Pulse ignores
  request fields it does not know. A field's name is its serializer's: renaming a
  column never renames a field (`source=`).
- **Breaking** means a new version line (_Releases_, _Which number_): an endpoint,
  a field or an enum value removed or renamed; a new required request field; a
  narrower range of accepted values; a changed type, status, error shape,
  authentication or order of answers; a changed alert webhook payload.
- **Deprecation comes first, whatever the version.** A deprecated operation is
  marked `deprecated: true` in the schema, and every answer it gives below 400
  carries `Deprecation: @<Unix seconds of the day it was deprecated>`
  ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)) and
  `Link: <notice>; rel="deprecation"`. Once its removal is decided, from how much
  it is still used, it also carries `Sunset: <HTTP date of its removal>`
  ([RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)), and the schema
  `x-sunset`. An error answer carries none of them. It is removed at the earliest
  in the first release after its sunset, which is at least 90 days and one
  release after the release that deprecated it; a new version number never
  shortens that. A deprecated field is marked `deprecated: true` in the schema
  and named in the release notes; it gets no header, since the headers name an
  operation.

For a developer: `core.deprecation.deprecated(since=..., link=...)` on the view's
method, above or below its `extend_schema`, and `sunset=...` once removal is
decided (one under 90 days after `since` fails at import); for a field,
`extend_schema_serializer(deprecate_fields=[...])` on its serializer; for a request
parameter, `OpenApiParameter(deprecated=True)` or `deprecate_fields`, and
`core.deprecation.deprecated_parameters("<name>")` on the view's method; a line in
the release notes' _Deprecated_ section either way; then `make openapi`.

Each use is logged at INFO, `deprecated operation used` or
`deprecated parameter used`, with the route, the method, a person's membership
id or an API key's id and prefix (never the key), and the parameter; the
organization is on every line. Their count over a
release decides the sunset. A deprecated field in an answer cannot be counted: Pulse cannot tell whether a
client reads it.

CI compares `docs/openapi.yaml` with the last release's (`oasdiff breaking`) and
fails a breaking change unless the version went up as _Which number_ says; and it
fails an operation removed before its sunset, or never deprecated, whatever the
version (`.github/compat_removals.py`). The webhook payload is not in the schema:
review alone checks it.

### API documentation

Pulse describes its own API, generated from the code
([ADR 0028](docs/adr/0028-api-documentation.md)):

| URL | What |
| --- | --- |
| http://localhost:8100/docs | Swagger UI: every endpoint, its fields and limits, its errors and examples, and a form to try it |
| http://localhost:8100/schema | the OpenAPI 3 schema itself, YAML. `?format=json` gives JSON |
| `docs/openapi.yaml` | the same schema, committed: every API change is in a pull request's diff, collapsed until a reviewer expands it |

Both need no token: they describe routes and shapes, never data. They count
against the rate limit, like the rest of the API. Every file `/docs` loads is
Pulse's own, served from `/static/`; nothing comes from a CDN.

To try the calls that need a token, from `/docs`:

1. Open `POST /login`, press **Try it out**, put your email and password in the
   body, press **Execute**, and copy `access_token` from the answer (without the
   quotes).
2. Press **Authorize** at the top, paste the token, press **Authorize**, then
   **Close**. A lock now shows closed on the endpoints that need it.
3. Open `GET /t/{slug}/monitors/`, press **Try it out**, type your slug (`acme`),
   press **Execute**. Every call from the page now sends
   `Authorization: Bearer <token>`.

The page forgets the token on reload. An expired token makes the calls answer 401:
after 15 minutes, log in again, or send the `refresh_token` to `POST /token/refresh`,
and repeat step 2 with the new `access_token`.

**After changing an endpoint** (a route, a field, a status, an error), update its
description in that app's `openapi.py` and write the schema again:

```bash
make openapi
```

**Adding an endpoint**, in order:

1. In the app's `openapi.py`, an `extend_schema(...)` named after its operation id:
   `monitors_create`, the tag, then the action (`list`, `retrieve`, `create`,
   `partial_update`, `destroy`, or a verb). Copy a neighbour: summary,
   description, parameters (`TENANT_PARAMETERS` from `orgs/openapi.py` under
   `/t/<slug>/`), request, responses with every error it can answer, examples.
2. That decorator on the view method: `@openapi.monitors_create`.
3. In `tests/core/test_openapi.py`, its path and id in `OPERATIONS`, its errors in
   `ERRORS`, and its id in `PUBLIC` if it needs no token.
4. A case in `tests/orgs/test_every_route.py` (and, if public, in `PUBLIC` of
   `tests/accounts/test_authentication.py`).
5. `make openapi`, and commit `docs/openapi.yaml` with the change.

It runs `docker compose --profile demo exec api python manage.py spectacular --file docs/openapi.yaml --validate --fail-on-warn`:
`spectacular` is drf-spectacular's command that generates the schema, `--file`
where to write it, `--validate` checks it against the OpenAPI specification, and
`--fail-on-warn` makes any warning an error, such as a view without its
`extend_schema`. Commit `docs/openapi.yaml` with the change. CI runs the same
command and fails when the committed file differs from what the code generates
(_Continuous integration_). The warning comes only for a plain `APIView`; a view
with a `serializer_class` is described without `extend_schema`, and it is
`tests/core/test_openapi.py` that fails, because the operation has no summary,
description or example, or an id it does not list. The schema's description holds what is true of every
endpoint (the response contract, logging in, errors, rate limits): it is
`config/api_description.py`.

GitHub shows `docs/openapi.yaml` collapsed in a pull request's diff (`.gitattributes`
marks it as generated). Reviewers expand it whenever the API contract changes.

Not in the schema, and named in its description: `/t/<slug>/status/live` (an HTML
page), the status API's `OPTIONS` preflight, `HEAD` and `OPTIONS` in general, and
the two docs routes. The body of the alerts Pulse sends to receivers is described
in _Alerts_ below, not in the schema.

### Teams

An organization's people can be grouped in teams (ERP, Payroll), and a monitor
belongs to at most one. A monitor in no team is the organization's own, such as
the company website. Teams live in each organization's schema, like its monitors,
so another organization's teams are out of reach (_Database_).

- **Creating a team**: `POST /t/<slug>/teams/` with `{"name"}`, by the owner or an
  admin. It starts with nobody in it and no monitor. The name loses the spaces
  around it, is 1 to 100 characters, and is unique in the organization ignoring
  case: "erp" next to "ERP" is a 409 `{"detail": "A team named \"erp\" exists."}`.
  The answer (201) is the team as `GET /t/<slug>/teams/<id>/` shows it.
- **Changing a team**: `PATCH /t/<slug>/teams/<id>/` with `{"name"}`, its
  `degraded_latency_ms` (the slow-response default of its monitors, _Slow
  responses_), its `availability_target` (_Availability targets_), or any of
  them, by the team's lead, an admin or the owner. Its monitors and people stay.
- **Deleting a team**: `DELETE /t/<slug>/teams/<id>/`, by the owner or an admin,
  answers 204. Everyone's place in the team goes with it; their memberships of the
  organization stay. A team that still has monitors is not deleted: 409
  `{"detail": "This team has 4 monitors. Move them to another team or to
  organization level first."}`, so no monitor ends up in no team without someone
  deciding it. Deleted monitors (_Deleting a monitor_) do not count: they move to
  organization level with the team's deletion, one `monitor.moved` audit entry
  each. A team with API keys in use is not deleted either: 409
  `{"detail": "This team has 2 API keys in use. Revoke them first."}`; its revoked
  and expired keys are deleted with it. Each deletion writes a log line,
  `team_deleted`, with who did it.
- **Moving a monitor**: `PUT /t/<slug>/monitors/<id>/team/` with
  `{"team_id": <a team's id>}`, or `{"team_id": null}` for organization level, by
  the owner or an admin. Only its team changes: its checks, uptime, incidents,
  alerts and contact stay, and an open incident stays open. From then on the new
  team's lead and members may change it, and the old team's may not. The same team
  again changes nothing.
- **Creating a monitor needs `team_id`**: the id of one of the organization's
  teams, or `null` for a monitor of the organization's own. A script then says
  where each monitor goes, and keeps working when the organization has five teams
  instead of one. Without it the answer is 400
  `{"team_id": ["This field is required."]}`; with an id that is no team of this
  organization, 400 `{"team_id": ["No team of this organization has this id."]}`.
  A `PATCH` that sends `team_id` changes nothing: moving is the call above.
- **Every monitor answer carries `team` and `contact`**: `team` is
  `{"id": 3, "name": "ERP"}`, or `null` for the organization's own; `contact` is
  `{"id": <membership id>, "email"}`, the person to ask about the monitor (the
  creator, unless creation named someone else or nobody), or `null`. Being a
  monitor's contact gives no right over it: who may change it depends on roles (_Roles_, below).
- **Setting the contact**: `PUT /t/<slug>/monitors/<id>/contact/` with
  `{"contact_id": <membership id>}`, `{"email": "<email>"}` (a lead knows a
  colleague's email, not their membership id), or `{"contact_id": null}` for
  nobody, by the lead of the monitor's team, an admin or the owner; for a monitor
  in no team, an admin or the owner. Any active member of the organization may be
  the contact, in the team or not. A lead whose organization role is member names
  someone else by email only (by id, only themselves or `null`; any other id is the
  role's 403, before the id is looked up): the answer shows the contact's email, and
  the member list is the owner's and admins'. The answer (200) is the monitor.
  Sending both
  keys or neither is a 400 on `non_field_errors`; an id that is no active member
  here is a 400 on `contact_id`, an email no active member has a 400
  `{"email": ["No active member of this organization has this email."]}`, the
  same whatever the reason. Anyone else gets the role's 403 first, before anyone
  is looked up. Only the contact changes: the team, checks, uptime, incidents and
  alerts stay, and a monitor without a contact is still checked. No password is
  asked again.
- **Stepping down, or clearing it**: `DELETE /t/<slug>/monitors/<id>/contact/`
  answers 204 and leaves the monitor without a contact. Its contact may always step
  down, whatever their role, and still reads it; clearing someone else's takes what
  setting it takes. On a monitor with no contact it changes nothing.
- **Naming the contact on creation**: `POST /t/<slug>/monitors/` takes
  `contact_id`, a membership id or `null`. Without it the creator is the contact
  (nobody, for an API key). Naming anyone else, or nobody, takes what setting the
  contact takes: a member of the team may only leave it out or name themselves,
  anything else is a 403; a lead whose organization role is member may also send
  `null`, and names someone else afterwards, by email. A `PATCH` that sends `contact_id` changes nothing.
- Each change of contact writes one log line (`monitor_contact_set`,
  `monitor_contact_cleared`, `monitor_contact_released`) with who did it, the
  monitor, and the previous and new contact's membership ids.
- **Filtering**: `GET /t/<slug>/monitors/?team=3` lists that team's monitors,
  `?team=none` those in no team; the answer's `count` is how many there are. A
  value that is neither a team's id nor `none`, or an id that is no team here, is
  a 400 on `team`. `?in_maintenance=true` lists the monitors in a maintenance
  window now, `false` the others; `?contact=none` the monitors without a contact
  (any other value is a 400). The filters combine.
- **Reading teams**: `GET /t/<slug>/teams/` lists every team by name with how
  many people are in it and its leads, 20 a page by default (`?limit`, `?offset`);
  `GET /t/<slug>/teams/<id>/` adds its roster, everyone in it with their role
  (`lead` or `member`) and when they were added. Every member of the organization
  reads every team, its people's emails included (SECURITY.md, attack 2).
- **Putting someone in a team**: `POST /t/<slug>/teams/<id>/members/` with
  `{"email", "role"}`, `role` being `member` or `lead`. The team's lead puts members
  in it; the owner and admins put anyone, in either role. The email is that of an
  active member of the organization, in any case; one that no active member has
  is a 400 `{"email": ["No active member of this organization has this email."]}`,
  the same whether it has no account or belongs to another organization's member,
  and someone already in the team is a 409 `{"detail": "colleague@example.com is
  already in this team."}`. The answer (201) is their place in the team as the
  roster shows it: `id` (their membership's id), `email`, `role`, `added_at`. A
  person may be in several teams, with a role in each.
- **Changing a role in a team**: `PATCH /t/<slug>/teams/<id>/members/<membership id>/`
  with `{"role"}`, by the owner or an admin: they alone make or unmake leads. The
  membership id is the `id` in the team's roster. The same role again changes
  nothing.
- **Taking someone out, and leaving**: `DELETE
  /t/<slug>/teams/<id>/members/<membership id>/` answers 204. The owner and admins
  take anyone out, the team's lead a member; anyone leaves a team they are in.
  Their membership of the organization and their other teams stay.
- **A team with no lead** is allowed: a new team has none until an admin names
  one, and its last lead may leave or be made a member. `"leads": []` in
  `GET /t/<slug>/teams/` shows it; the owner and admins do a lead's work there
  meanwhile.
- **Your teams**: `GET /t/<slug>/` lists, under `teams`, each team you are in by
  name, with your role in it: `[{"id": 3, "name": "ERP", "role": "lead"}]`.
- Each change to a team's people writes one log line (`team_member_added`,
  `team_member_role_changed`, `team_member_removed`, `team_left`) with who did it,
  the team and the membership.

As the owner of `my-team` (_Quick start_, step 8), create a team and keep its id:

```bash
TEAM=$(curl -s -X POST localhost:8100/t/my-team/teams/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"name": "ERP"}' | python3 -c 'import sys, json; print(json.load(sys.stdin)["id"])')
echo "$TEAM"
```

The first line creates the team and passes the answer to `python3`, which takes
its `id` into `TEAM`; the second prints it. Rename it, as its lead could too; the
answer is the team with its new name:

```bash
curl -s -X PATCH localhost:8100/t/my-team/teams/$TEAM/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"name": "ERP systems"}' | python3 -m json.tool
```

Then list the teams, move the `shop` monitor of step 9 into the team, and list the
monitors in no team, which no longer holds `shop`:

```bash
curl -s localhost:8100/t/my-team/teams/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
SHOP=$(curl -s "localhost:8100/t/my-team/monitors/?team=none" -H "Authorization: Bearer $TOKEN" | python3 -c 'import sys, json; print([m["id"] for m in json.load(sys.stdin)["results"] if m["name"] == "shop"][0])')
curl -s -X PUT localhost:8100/t/my-team/monitors/$SHOP/team/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d "{\"team_id\": $TEAM}" | python3 -m json.tool
curl -s "localhost:8100/t/my-team/monitors/?team=none" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

`SHOP` takes the id of the monitor named `shop` among those in no team. The
`PUT`'s body is in double quotes so that the shell puts in `$TEAM`; its answer is
the monitor, with `"team": {"id": <the team's id>, "name": "ERP systems"}`.

Put yourself in the team as its lead, then read the organization, which now lists
the team among yours:

```bash
curl -s -X POST localhost:8100/t/my-team/teams/$TEAM/members/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"email": "you@example.com", "role": "lead"}' | python3 -m json.tool
curl -s localhost:8100/t/my-team/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

The first answers your place in the team: `id`, your membership's id, then your
email, `"role": "lead"` and `added_at`. The second ends with
`"teams": [{"id": <the team's id>, "name": "ERP systems", "role": "lead"}]`. A
colleague who has joined (_People_, below) is put in the team the same way, with
their email and `"role": "member"`. Then take your membership id from the team's
roster, make yourself a member of the team, and leave it:

```bash
ME=$(curl -s localhost:8100/t/my-team/teams/$TEAM/ -H "Authorization: Bearer $TOKEN" | python3 -c 'import sys, json; print([p["id"] for p in json.load(sys.stdin)["roster"] if p["email"] == "you@example.com"][0])')
curl -s -X PATCH localhost:8100/t/my-team/teams/$TEAM/members/$ME/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"role": "member"}' | python3 -m json.tool
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE localhost:8100/t/my-team/teams/$TEAM/members/$ME/ -H "Authorization: Bearer $TOKEN"
```

`ME` takes the `id` of the roster's entry with your email. The `PATCH` answers your
place with `"role": "member"`: the team has no lead now, which is allowed, and as
the owner you still do a lead's work in it. The `DELETE` prints `204`: you have
left the team and are still the organization's owner. Leaving also undoes the
`POST`.

To undo the move: move `shop` back with `{"team_id": null}`, then delete the team:

```bash
curl -s -X PUT localhost:8100/t/my-team/monitors/$SHOP/team/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"team_id": null}' | python3 -m json.tool
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE localhost:8100/t/my-team/teams/$TEAM/ -H "Authorization: Bearer $TOKEN"
```

The last prints `204`; before the move back it would print `409`. `make seed`
creates `ERP` in `acme`, with its lead and a member, and sign-up and the migration
create no team, so every monitor that existed before teams is in none.

### Roles

Every member of an organization reads everything in it: every monitor with its
checks, uptime and incidents, and every team with its people. Who may change what
depends on two roles ([ADR 0035](docs/adr/0035-roles-in-two-scopes.md),
[ADR 0036](docs/adr/0036-visibility-inside-an-organization.md)):

- **In the organization** (`role` in `GET /t/<slug>/` and `GET /me/organizations`):
  `owner`, one per organization, `admin` or `member`. The owner and admins may
  change everything, in every team, without being in it. The organization's people
  are theirs too (the member list, invites), and making or unmaking an admin is
  the owner's alone (_People_, below).
- **In each team a member is in** (`role` in `GET /t/<slug>/teams/<id>/`'s
  roster, and in `teams` of `GET /t/<slug>/`): `lead` or `member`. A member's
  powers come from their teams only, and add up: a lead of Payroll who is a member
  of ERP has a lead's powers on Payroll's monitors and a member's on ERP's.

On a monitor of a team:

| Who | May |
| --- | --- |
| A member of the team | create the team's monitors, change them (every field but `is_public`, and the name while public), check one now, open an incident by hand on one that is not public, set maintenance ending at most 24 hours after the window's start, shorten or end any window; leave the team |
| Its lead | also make one public or private, rename a public one, open an incident by hand on a public one, delete one and restore a deleted one, set longer maintenance, set or clear one's contact (or name any contact on creation); rename the team and set its slow-response default and its availability target, put members in it and take members out |
| The owner, an admin | all of it, on every team's monitors; create and delete teams, make and unmake leads, put anyone in a team or take them out, move a monitor to another team or to organization level |
| Anyone else in the organization | read them, and step down as the contact of one they are the contact of; nothing more |

A monitor in no team (`"team": null`) is the organization's: only the owner and
admins create, change, check now, delete, open an incident on it or set its
contact. A member in no team, as every new member is until a lead or an admin puts
them in one (_Teams_), reads everything and changes nothing but stepping down as a
monitor's contact. `make seed` gives `acme` one account of each
kind to try (_Shortcuts_).

A change the caller's roles do not allow answers 403
`{"detail": "Your role does not allow this.", "code": "role_not_allowed"}`, after
the 404 of a monitor or a team that is not there and the 400 of an invalid body.
An owner or admin acts only from a session that proved their second factor,
in a team they lead too (_A second factor_): until then every change, and the
member list, invites, keys and destinations, answer 403 `mfa_required` (prove it
with `POST /reauth` and a code, or log in with the code), or
`mfa_enrollment_required` while they have none (`POST /me/mfa`). It comes where
the role's 403 would, after it, and before `reauth_required`. Members, leads and
API keys are not asked.

Putting someone in a team is the one exception among changes to monitors and
teams: an email that no active member has is a 400 only for a caller who may put
people in that team, after the 403, so nobody else learns from it who is a member
of the organization. Only a lead or
above changes the text the status page shows (a public monitor's name, a cause
typed by hand), and the page lists a monitor's incidents opened since it was last
made public (_Status page_).

Maintenance: a member of the monitor's team sets `maintenance_until` at most 24
hours after the window's start, a lead or above further; anyone who may change
the monitor shortens or ends any window; nobody sets one more than 92 days ahead
(_Maintenance windows_).

### People: invites, the member list, roles and ownership

An organization starts with its owner alone. The owner and admins bring people in
with invites. When Pulse sends mail, an invite is mailed to the person
([ADR 0050](docs/adr/0050-mail-that-carries-a-token.md)); without mail, it is a
token the inviter hands over ([ADR 0040](docs/adr/0040-invites-without-email.md)).

- **Inviting.** `POST /t/<slug>/invites/` with `{"email", "role"}`, `role` being
  `member` or `admin`. When Pulse sends mail, the person gets a link with the token
  at that address, and the answer (201) holds the invite with `token` null and
  `mail_status` `queued`. Without mail, the answer holds the `token`, this once,
  and `mail_status` `not_sent`: send it to the person yourself (chat, a call).
  Pulse keeps only its hash. The token works once, for 7 days, and only for an
  account with that email, in any case.
  The answer is the same whether or not the email has an account; an active member
  of this organization already is a 409. The owner and admins invite members; only
  the owner invites admins, with a password typed in the last 5 minutes (_API_, _A
  recent password_). Several invites for one email may be pending: the first used
  joins, the others then answer 409.
- **Joining.** Someone new signs up with the token instead of an organization:
  `POST /signup` with `{"email", "password", "invite_token"}`; no organization is
  created for them. Someone with an account logs in and sends `POST /invites/accept`
  with `{"token"}`; their other organizations are untouched. Either way they get the
  invite's role, in no team: they read everything and change nothing until a lead
  or an admin adds them to a team (_Roles_). A token that is unknown, used, revoked
  or expired, or for another email, answers one 400 that never says which.
- **Pending invites.** `GET /t/<slug>/invites/` lists those not used, revoked or
  expired, newest first, never their tokens, each with its `mail_status`:
  `queued`, `sent` (the mail relay took it), `refused` (the relay refused the
  address for good) or `not_sent` (no mail goes: mail is off, or the retries ran
  out). `DELETE /t/<slug>/invites/<id>/` revokes one, and revoking an admin's
  invite is the owner's. Both for the owner and admins.
- **Resending.** `POST /t/<slug>/invites/<id>/resend/`, when Pulse sends mail:
  a new link goes to the same address, the one mailed before stops working, and
  the invite works 7 days from now. Whoever may make an invite of that role, at
  most 3 times an invite in a clock hour (429 with `limit`
  `invite_resends_per_hour`); without mail it is a 409: revoke it and invite again.
- **The member list.** `GET /t/<slug>/members/`, for the owner and admins: each
  member's membership id, email, role, when they joined and who invited them
  (`invited_by`, the inviter's email; `null` for the owner who signed up, or once
  that account is gone), 20 a page by default (`?limit`, `?offset`).
- **Promotion and demotion.** `PATCH /t/<slug>/members/<id>/` with
  `{"role": "admin"}` or `{"role": "member"}`, `<id>` from the member list: the
  owner alone, with a recent password. A demoted admin has a member's access from
  their next request, and the invites they made that are still pending are
  revoked. `owner`, or the owner's own entry, is a 400: ownership moves only by a
  transfer, below. Teams and team roles do not change.
- **Transfer of ownership.** `POST /t/<slug>/ownership/` with
  `{"membership_id": <id>}`, `<id>` from the member list: the owner alone, with a
  recent password, to another active admin. The answer (200) is the new owner's
  entry, as the member list shows it. The former owner is an admin from their next
  request and keeps their sessions, teams, team roles and the monitors they are
  the contact of; the invites to be an admin they made and that are still pending
  are revoked with it, their invites to be a member still work. A member, the
  owner themselves, someone whose account is gone and anyone not in this
  organization answer one 400 on `membership_id`: make a member an admin first.
  There is never more or less than one owner, also when two transfers run at once
  ([ADR 0040](docs/adr/0040-invites-without-email.md)).

Each of these changes writes one log line (`invite_created`, `invite_revoked`,
`invite_resent`, `invite_accepted`, `member_role_changed`, `ownership_transferred` with the number
of invites it revoked) with who did it and where, never the token.

As the owner of `my-team`, with `$TOKEN` from a login with a code in the last 5
minutes (_Quick start_, step 8), invite a colleague as a member and keep the
token:

```bash
MATCH='query=to:colleague@example.com subject:invited'
BEFORE=$(curl -sG localhost:8025/api/v1/search --data-urlencode "$MATCH" \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["messages_count"])')
curl -s -X POST localhost:8100/t/my-team/invites/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"email": "colleague@example.com", "role": "member"}' | python3 -m json.tool
for try in $(seq 20); do
  COUNT=$(curl -sG localhost:8025/api/v1/search --data-urlencode "$MATCH" \
    | python3 -c 'import sys, json; print(json.load(sys.stdin)["messages_count"])')
  [ "$COUNT" -gt "$BEFORE" ] && break
  sleep 0.5
done
if [ "$COUNT" -gt "$BEFORE" ]; then
  INVITE_TOKEN=$(curl -sG localhost:8025/view/latest.txt --data-urlencode "$MATCH" \
    | sed -n 's/.*#token=\([A-Za-z0-9_-]*\).*/\1/p')
else
  INVITE_TOKEN=; echo 'No new invitation in Mailpit after 10 s: docker compose logs worker'
fi
```

The `curl -X POST` answers the invite, with `"token": null` and `"mail_status":
"queued"`: development sends it by mail, to Mailpit. As in _Quick start_, step 8,
the lines before it count the invitations to that address already there, and the
loop takes the token from the new one as soon as it arrives. With mail off, the
invite's answer holds the token instead, shown once:
`INVITE_TOKEN=<its "token">`. In real use your colleague opens the mail; here,
sign up as them, with their own password:

```bash
curl -s -X POST localhost:8100/signup -H 'Content-Type: application/json' \
  -d "{\"email\": \"colleague@example.com\", \"password\": \"their own long passphrase\", \"invite_token\": \"$INVITE_TOKEN\"}" | python3 -m json.tool
```

It answers 201 with the colleague's new account, its `organization` being
`my-team` with the role `member`.
Sending it a second time answers 400 `{"invite_token": ["This invite is not
valid."]}`: the token has been used.

Someone who already has an account accepts instead, logged in as themselves, their
access token in `THEIR_TOKEN` (from `POST /login`, as `TOKEN` is):

```bash
curl -s -X POST localhost:8100/invites/accept -H "Authorization: Bearer $THEIR_TOKEN" \
  -H 'Content-Type: application/json' -d "{\"token\": \"$INVITE_TOKEN\"}" | python3 -m json.tool
```

It answers 201 with the organization and their role there. An invite not used yet
is revoked with its `id`, from the invite's answer or `GET /t/my-team/invites/`, in
place of `3`; `-i` prints the status line, `204 No Content`:

```bash
curl -i -X DELETE localhost:8100/t/my-team/invites/3/ -H "Authorization: Bearer $TOKEN"
```

Back as the owner, list the members and make the colleague an admin, with their
`id` from the list in place of `2`:

```bash
curl -s localhost:8100/t/my-team/members/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
curl -s -X PATCH localhost:8100/t/my-team/members/2/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"role": "admin"}' | python3 -m json.tool
```

More than 5 minutes after the login, the `PATCH` answers 403
`{"detail": "Confirm your password.", "code": "reauth_required"}`: confirm it with
`POST /reauth` and the password and a code (_API_, _A recent password_), and send
it again with the new token.

Then hand the organization to the colleague, now an admin, with the same `id`:

```bash
curl -s -X POST localhost:8100/t/my-team/ownership/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"membership_id": 2}' | python3 -m json.tool
curl -s localhost:8100/t/my-team/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

The first answers the colleague's entry with `"role": "owner"`; the second shows
your own `"role": "admin"`. Sending the first again answers 403
`{"detail": "Your role does not allow this.", "code": "role_not_allowed"}`: you are
no longer the owner. To undo it, the colleague hands it back with your `id` from
`GET /t/my-team/members/`, logged in as themselves with a code: as the owner they
first set up a second factor of their own (_Quick start_, step 8), or the answer
is 403 `mfa_enrollment_required`.

### Deleting and restoring an organization

`DELETE /t/<slug>/`, by the owner only, with the password typed in the last 5
minutes (and the second factor proven, as for every owner action), answers 202:

```json
{
  "organization_id": "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07",
  "slug": "acme",
  "name": "Acme",
  "deleted_at": "2026-12-17T09:00:00Z",
  "purge_after": "2026-12-24T09:00:00Z"
}
```

No body is read. An admin or a member gets 403 `role_not_allowed`, an API key 403
`key_not_allowed`, an owner whose session has not proven the second factor 403
`mfa_required` (`mfa_enrollment_required` with none set up), and one without a
recent password 403 `reauth_required`.

- From the commit on, every URL under `/t/<slug>/` answers 404 to everyone, as an
  unknown slug does, in every API process: members, API keys, the status page
  and `status/live` alike. `GET /me/organizations` leaves it out, and its
  invitations are refused as invalid.
- Nothing of it runs: no check, no roll-up, no alert, no delivery, no invite
  mail, including tasks queued before the deletion.
- Everything is kept as it is until `purge_after`: members and their roles,
  teams, monitors with their checks and incidents, destinations, deliveries
  (still `pending`, not sent), API keys and the audit log.
  `purge_after` is `deleted_at` plus `PULSE_GRACE_DAYS` days (default 7), on the
  database's clock, stored at the deletion: changing the setting later changes
  nothing already deleted. Past it, the night's purge removes it for good
  (_The purge_).
- The slug stays taken through the deletion, the purge and
  `PULSE_SLUG_REUSE_DAYS` days after it (90 by default): a sign-up with it answers
  409. Then anyone may take it.
- A second `DELETE` answers 404.

`POST /me/organizations/<slug>/restore`, by its owner, with the password typed in
the last 5 minutes and the second factor proven, before `purge_after`, answers 200
with the organization as `GET /me/organizations` lists it (`organization_id`,
`slug`, `name`, `role`). No body is read.

- Members, teams, monitors and their history, destinations and API keys are as
  they were; checks resume at the next tick.
- Deliveries still waiting are never sent: each ends `skipped` with the reason
  `organization_was_deleted`, and stays in the delivery log. A delivery whose
  attempt was in flight at that very moment finishes and is recorded.
- An incident open at the deletion stays open until checks resolve it; failures
  checked before the deletion still count toward one. The days it was deleted
  show as not observed in the daily figures, never as up.
- 404, with the same body, for a slug that does not exist, an organization that
  is not deleted, one past its `purge_after`, and anyone who is not its owner: an
  admin, a member, someone of another organization. Only the owner learns, from a
  403 (`mfa_required`, `mfa_enrollment_required`, `reauth_required`), that it can
  be restored.

Only the owner restores: if the owner can no longer log in, nobody can. Why, and
the other choices: [ADR 0061](docs/adr/0061-deleted-organizations.md).

**Holding a slug.** An operator can keep a slug from ever going to anyone else
once its organization is purged (abuse, impersonation). Typed in the checkout on
the host:

```bash
make hold-slug SLUG=acme REASON="impersonation report" OPERATOR="Ops Carol"
```

It holds the slug for ever on the organization that has it, active, deleted or
purged, prints `acme (<public id>) is held for ever.` and writes `slug.held`, with
the reason, to the operator log; the organization works as before. A malformed or
reserved slug, or one no organization has, is refused and nothing changes; a slug
held for ever already stays as it is. No undo: lifting a hold is not built. A hold
lives on the organization's row: dropping an organization nobody joined removes it
with the row. `make slug-holds` lists each held slug, `acme <public id> active for
ever`, and changes nothing ([ADR 0059](docs/adr/0059-purge.md), _Part 3_).

### API keys

A script, a CI pipeline or a deploy tool calls one organization's API with an API
key instead of a person's token
([ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)). The owner and admins make,
list and revoke them; nobody else, and no key.

- **Making one.** `POST /t/<slug>/api-keys/` with `{"name", "team_id", "role",
  "expires_in_days"}`. With `team_id` null the key is the organization's, with the
  role `admin` or `member`; with a team's id it is that team's, with the role
  `lead` or `member` there. `expires_in_days` is 1 to 365, or null for a key that
  never expires. The answer (201) holds the key in its `key` field, this once:
  Pulse keeps only its hash and its first 8 characters after `pulse_key_`, the
  `prefix` shown in lists and logs. An organization has at most 50 keys not
  revoked; the 51st is a 409 `limit_reached`.
- **Using one.** `Authorization: Bearer <key>`, as a token is sent, on any URL
  under `/t/<slug>/` of its organization. A key may do what a person with its roles
  may (_Roles_), except act on people (the member list, invites, roles, the people
  of teams, naming a monitor's contact by id), on keys, on destinations and the
  delivery log, transfer ownership, delete the organization, or anything that
  needs a recent password: those answer 403
  `{"detail": "An API key cannot do this.", "code": "key_not_allowed"}`. Outside
  `/t/<slug>/`, or in another organization, a key is a 401, as a bad token is.
  Where an answer names people (a team's `leads` and `roster`, a monitor's
  `contact`), a key gets each by membership id with `email` null, in id order; it
  still names a contact by email.
  `GET /t/<slug>/` answers a key with its role there, or with `role` null and its
  one team in `teams`. A monitor made with a key has no contact.
- **Listing and revoking.** `GET /t/<slug>/api-keys/` lists the keys not revoked,
  newest first, expired ones included, with their `prefix`, who made each, and
  `last_used_at` (written at most once a minute); `?revoked=true` adds the revoked
  ones, until 90 days after they ended (_Ended API keys_).
  `DELETE /t/<slug>/api-keys/<id>/` revokes one: its next request is a 401.
  Never the key itself. Each make and revoke writes one log line
  (`api_key_created`, `api_key_revoked`) with the key's id and prefix.
- **Limits.** 120 requests a minute per key, and 600 a minute for all the keys of
  an organization together, not per address, refused requests included; the 429
  comes before any other answer and names the limit reached in `limit`. 10
  well-formed keys a minute that are no usable key, from one address
  (`PULSE_WRONG_KEY_LIMIT_PER_MINUTE`), and every key from there waits for the
  next minute.
- **Rotating one.** Make the new key, deploy it where the old one is used, wait
  until the old key's `last_used_at` stops moving, then revoke the old one.

As the owner of `my-team`, with `$TOKEN` (_Quick start_, step 8), make a key for
the organization that may read everything and change nothing, and keep it:

```bash
KEY=$(curl -s -X POST localhost:8100/t/my-team/api-keys/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "status script", "team_id": null, "role": "member", "expires_in_days": 30}' \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["key"])')
curl -s localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $KEY" | python3 -m json.tool
```

The first command keeps only the key, in `KEY`; the second lists the monitors with
it. List the keys and revoke this one with its `id` from the list in place of `1`;
`-i` prints the status line, `204 No Content`:

```bash
curl -s localhost:8100/t/my-team/api-keys/ -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
curl -i -X DELETE localhost:8100/t/my-team/api-keys/1/ -H "Authorization: Bearer $TOKEN"
```

The same monitor list with `$KEY` now answers 401.

### Alert destinations

Where an organization's alerts will go: its webhooks, Slack channels and
mailboxes ([ADR 0046](docs/adr/0046-destinations.md)). The owner and admins list,
make, change, delete and restore them; a member gets `403` on every route, the
lists too, and so does every API key (`key_not_allowed`). Every alert of the
organization goes to each of them (_Alerts_); an organization with none is not
alerted.

- **A recent password** is needed to make, restore or delete one, to give one a
  new `url` or `to`, and to switch an inactive one back on: your password typed in the last 5 minutes, or `403`
  `reauth_required`; then `POST /reauth` and send it again. A new or restored
  destination receives every alert, as a new URL does.
- **A webhook.** `POST /t/<slug>/destinations/` with
  `{"name": "On-call", "type": "webhook", "url": "https://hooks.example.com/T0/abc"}`.
  The answer (201) holds `secret`, `whsec_` and 43 characters, this once: the
  receiver checks each alert's signature with it. Afterwards the URL shows as
  `https://hooks.example.com/…` with a `url_fingerprint`; the full URL and the
  secret are kept encrypted (_The secrets key_).
- **A Slack channel.** `{"name": "#ops", "type": "slack", "url": "<the incoming webhook URL>"}`.
  In Slack: create an app at api.slack.com/apps, turn on **Incoming Webhooks**,
  press **Add New Webhook to Workspace**, pick the channel, and copy the URL
  (`https://hooks.slack.com/services/T…/B…/…`). It shows as
  `https://hooks.slack.com/services/T…/B…/…` without its last part, which is
  the credential.
- **A mailbox.** `{"name": "Ops mail", "type": "email", "to": "ops@acme.test"}`:
  one address, without a display name. Refused while mail is off (_Sending mail_).
- **The URL must be one Pulse may call:** `http` or `https`, no user or password,
  at most 2048 characters, and a public address, as a monitor's URL; private
  hosts only through `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` (`catcher` in
  development). A Slack URL must start with `PULSE_SLACK_WEBHOOK_BASE`.
- **Changing one.** `PATCH /t/<slug>/destinations/<id>/` with any of `name`,
  `status` (`active` or `inactive`) and the type's `url` or `to`. A new `url` or
  `to` needs a recent password; a webhook keeps its secret. `type` never
  changes: delete it and make another. While the destination has open incidents
  (it was told one opened and not yet that it ended), a new `url` or `to` also
  needs `?confirm=true`: without it the answer is `409`
  `{"detail": "This destination has 2 open incidents. Send ?confirm=true to go ahead.", "code": "open_incidents", "count": 2}`,
  since their endings would go to the new address. Setting `status` to
  `inactive` skips what it was still to be sent; `active` again sends none of it.
- **Deleting and restoring.** `DELETE /t/<slug>/destinations/<id>/`, with
  `?confirm=true` while it has open incidents (the same `409`); what it was still
  to be sent is skipped, and a restore brings none of it back. A deleted destination is listed at `GET /t/<slug>/destinations/deleted/`
  with its `purge_after`, 7 days later (`PULSE_GRACE_DAYS`), and
  `POST /t/<slug>/destinations/<id>/restore/` brings it back as it was until then;
  `409` when a live one took its name meanwhile. The night after `purge_after` the
  purge clears its deliveries' error text and shown targets, then deletes it, or,
  while a delivery still names it, removes its URL, secret and configuration from
  its row and keeps its name for the delivery log (_The purge_). Its audit entries
  keep the address or shown URL they recorded.
- Names are unique among an organization's live destinations (`409`). Every
  change is in the audit log, without the URL or the secret.
- **Testing one.** `POST /t/<slug>/destinations/<id>/ping/` answers `202` with no
  body; the `deliveries` container then sends it one test, the way it sends alerts
  (_Sending to a destination_): a webhook a signed body with `"event": "ping"`, its
  `delivery_id` also the `webhook-id` and new for each test; Slack the line
  `Pulse test for destination <name>`; a mailbox a mail with the subject
  `[Pulse] test for destination <name>`, which counts against the mail limits.
  A new destination is tested once by itself. At most one test of a destination a
  clock minute and ten a clock hour (`destination_pings_per_minute`,
  `destination_pings_per_hour` in `orgs/limits.py`): past either, `429` with
  `Retry-After` and the `limit`. `409` `destination_inactive` for an inactive
  one. A test makes no delivery and is not in the delivery log; its result is the
  destination's `last_ping`: `at`, `status_code`, `duration_ms`, `error` (a code
  or a status; a mail refused for good its reply code only) and `confirmed_by`
  (`receiver`, `relay`, or null when not taken).
- **Health.** Every destination answer has `health`: `state` is `working` when
  the last delivery attempt or test to it was taken, `failing` when it was not,
  `untested` before the first; `since` is when it went into that state,
  `observed_at` when it was last used, and `reason`, while failing, the code of
  that failure (a delivery's `reason` or an attempt's error: `timeout`, `503`,
  `relay_unavailable`, ...). A failure on Pulse's side, such as the mail relay
  down, also shows `failing`, and its reason says so. An attempt cut short by a
  worker's end changes nothing.

#### Sending to a destination

Each notification (an incident opened, say) becomes one delivery per destination,
sent and retried on its own by the `deliveries` container
([ADR 0054](docs/adr/0054-delivery-per-destination.md)); one slow receiver never
holds back another.

- **What a webhook receives.** A `POST` of the JSON body, with `Content-Type:
  application/json`, `webhook-id: <the delivery's id>` and `X-Pulse-Signature:
  <hex HMAC-SHA256 of the raw body with the destination's secret>`. Check the
  signature over the bytes received, before parsing them.
- **What Slack receives.** `{"text": "<the line>"}` at the destination's URL,
  with `&`, `<` and `>` escaped, so a monitor named `<!channel>` notifies nobody,
  and with no link: a dot inside a word (a full-width or ideographic one too) shows
  as `․` and `://` as `∶//`, so a
  monitor named `evil.test` reads the same and links nowhere.
  400, 403, 404 and 410 (a webhook removed, revoked or archived) fail it at once,
  with Slack's word (`no_service`) as its error; 429 waits its `Retry-After`.
- **What a mailbox receives.** A plain-text mail from `PULSE_EMAIL_FROM` with the
  subject and text, `Auto-Submitted: auto-generated`, and a `Message-ID` made from
  the delivery's id; an incident's ending answers its opening (`In-Reply-To`), so
  mail clients thread them. It counts against the mail limits (_Sending mail_):
  over one, it waits for the next slot. A recipient refused for good fails it at
  once (`email_rejected`, the relay's words kept with every address removed); a relay that says "not now", or mail turned off, is
  retried within the window.
- **At least once.** A receiver may get the same delivery twice (a worker
  stopped after sending, before recording); every repeat has the same
  `webhook-id`, and a repeated mail the same `Message-ID`. Keep the ids you
  have handled and drop repeats; Slack shows a repeat twice.
- **Answers.** 2xx is sent. A redirect, 400, 405, 410, 413, 415 and 422 fail it at
  once: retrying would not change them. Anything else (401, 403, 404, 429, 5xx, no
  answer within `PULSE_DELIVERY_TIMEOUT_S`) is retried for
  `PULSE_DELIVERY_RETRY_MINUTES` from the first attempt, waiting 15 s, then
  doubling up to 5 minutes, with jitter; a `Retry-After` longer than that is
  waited for, up to 60 minutes. The body of an answer is never read.
- **Order and pace.** One incident's notifications reach a destination in order:
  its ending waits for its opening. One delivery at a time per destination, two at
  a time per organization, 600 attempts an hour per organization.
- **Not sent.** A delivery older than `PULSE_DELIVERY_MAX_AGE_HOURS` is `expired`; one
  whose destination was deleted or switched off is `skipped`; one whose URL now
  resolves to a private address, or whose secrets no configured key opens, fails
  with nothing sent. DEBUGGING.md, _An alert did not reach a destination_, reads
  why. `failed` means it was tried and refused, or tried until its window ended;
  `expired` means it was never tried in time.
- **Unsent deliveries.** Every minute, the `deliveries` container sweeps each
  organization. It queues again the deliveries whose queue message was lost: one
  `pending` for 2 minutes past its time, or `sending` with a lease that ran out (its
  worker died). It takes at most 1000 of each per organization and run, the oldest
  first. A lost message is attempted about 3 minutes after it was due at most, plus
  its wait in the queue. Alerts are delayed, not lost, while Redis or the broker is
  down. Checks missed meanwhile are not recreated. An outage ends nothing by itself.
  A delivery is tried once the broker is back, and ends `failed` only if that try
  fails and its retry window (counted from its first attempt) has passed. One older
  than `PULSE_DELIVERY_MAX_AGE_HOURS` ends `expired` with no attempt. While the
  `deliveries` queue is more than a minute deep, the sweep waits for it to drain
  ([ADR 0062](docs/adr/0062-unsent-deliveries.md)).

To sweep now instead of at the next minute, type this on the host. `docker compose
exec` runs the command in one of the containers listed, all of which work (type one
of them); `celery -A config call` queues the task by name from `public`, as beat
does, and it runs in the `deliveries` container, which takes its queue:

```bash
docker compose exec {api|worker|beat} celery -A config call notifications.tasks.sweep_deliveries
```

#### The delivery log

Every delivery and each of its attempts, read from the API: Pulse's record of what
was sent and what was not ([ADR 0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md)).
The owner and admins read it; a member gets `403`, and so does every API key
(`key_not_allowed`).

- **The log.** `GET /t/<slug>/deliveries/`, newest first, in pages of 20 (`?limit=`
  up to 100); follow `next` (`?before=<id>`) until it is null. Filters:
  `?destination=<id>`, `?status=failed` (`pending`, `sending`, `sent`, `failed`,
  `expired`, `skipped`), `?kind=incident.opened`, and `?from=` and `?to=` on when it
  was made, each a time with its offset (`2026-12-14T03:00:00Z`), `to` left out.
  `?status=failed`, `expired` and `skipped` list what was not sent.
- **One delivery.** `GET /t/<slug>/deliveries/<id>/`: the same item, every attempt
  in `attempt_list` (when it started and finished, its outcome, status code, error
  and duration, and where it went: `url` as the destination shows it, or `to` for a
  mailbox), and its `cycles`.
- **What an item answers.** `status` and `reason`; `confirmed_by`, once `sent`:
  `receiver` (the webhook or Slack answered 2xx) or `relay` (the mail relay took
  it; whether the mailbox got it is never known, and bounces and read receipts are
  not seen); while waiting, `next_attempt_at` (the next try), `retry_until` (the
  end of the retry window, once tried) and `expires_at` (when it is given up if
  never claimed). `next_attempt_at` can be after `retry_until`: a receiver's
  `Retry-After` past the window is waited for once. `fallback` is always `false`
  until fallback routes exist. `monitor_id` names the monitor it is about, still
  once a purge removed the monitor; `content_purged_at` says when that purge
  removed what it said.
- **Sending one again.** `POST /t/<slug>/deliveries/<id>/retry/` sends a `failed` or
  `expired` delivery again: `202` `{"id": 41, "status": "pending"}`, then the
  `deliveries` worker sends it as any delivery, with a new retry window
  (`PULSE_DELIVERY_RETRY_MINUTES` from its first attempt) and its age counted from
  the retry, so an old `expired` one is sent too. Its earlier attempts stay as they
  were, the next ones are numbered after them, and it carries the same `webhook-id`:
  a receiver that saw it before drops the repeat. An incident's opening sent again
  brings its ending after it: a `failed` or `expired` ending is sent again too, one
  the destination was never owed (its opening never tried) is made, and a `skipped`
  one stays skipped. Refused, in this order: `404` for a delivery of another
  organization or none, `404` when its destination was deleted, then `409` with
  `code` `in_progress` (pending or being sent), `already_sent`, `not_retryable`
  (skipped), `content_purged` (a purge of its monitor removed what it said),
  `destination_inactive`, `superseded` (its incident's ending was sent, or is being
  sent, to this destination: "opened" would arrive after it); then `429`
  (`manual_retries_per_hour`, 60 a clock hour for the organization). A retry
  refused before it is counted spends nothing; one refused under the lock (its
  delivery changed meanwhile) has spent a count.
- **Cycles.** `cycles` in the detail are the attempts between two retries and how
  each set ended, oldest first, with who sent it again and when (`retried_by`:
  an email, or `system` for an ending sent again with its opening); the last is the
  one running, or the one it ended with. They are read from the `delivery.retried`
  audit entries, which keep no error text: an ended cycle's `error` is its last
  attempt's. Once a purge stripped the delivery, an ended cycle shows no error and
  no `retried_by`.
- **A monitor's alerts.** `GET /t/<slug>/monitors/<id>/alerts/`, newest first, for
  everyone who reads the monitor, API keys too: each alert with `routed` and, for
  each destination told, the delivery's status, reason, attempts, last status and
  error, `sent_at`, `confirmed_by` and `next_attempt_at`. It names destinations
  (`name`, `layer`) and never their URL or address; a mail the relay refused for
  good shows its reply code only. `routed` is `false` when no
  destination was told (not a failure), and `null` for an alert from before
  destinations. A deleted monitor's alerts are listed again once it is restored.
- **Never shown:** a sealed URL, a secret, a receiver's answer, a header. Reasons
  and errors are codes or status codes; a relay's refusal of an email keeps its
  words with every address removed.
- **Kept** until the deliveries' retention, which is not built yet: until then,
  every delivery is kept, and goes with its organization. A deleted monitor's
  purge does not remove its deliveries: they stay listed with their status,
  reason, attempts and times, stripped of the alert's content (_The purge_), and
  are never sent again.

| What became of it | `status` | `reason`, or where it shows |
| ----------------- | -------- | --------------------------- |
| Accepted | `sent` | `confirmed_by`: `receiver` or `relay` |
| Refused, or never accepted in its window | `failed` | `receiver_refused`, `receiver_auth_refused`, `redirect_refused`, `slack_rejected`, `email_rejected`, `blocked_address`, `cannot_decrypt`, `send_failed`, `retry_window_ended`, `rate_limited` |
| Not sent in time | `expired` | `not_sent_in_time` |
| Cancelled | `skipped` | `destination_deleted`, `destination_inactive`, `monitor_deleted`, `organization_was_deleted` |
| Not routed | none | the alert's `routed` is `false` |
| Superseded: not a state, a refused retry of "opened" after its ending was sent | unchanged (`failed` or `expired`) | `409` `superseded` from the retry |

```bash
curl "localhost:8100/t/my-team/deliveries/?status=failed" -H "Authorization: Bearer $TOKEN"
curl -X POST localhost:8100/t/my-team/deliveries/<id>/retry/ -H "Authorization: Bearer $TOKEN"
```

The first lists what was refused for good; the second (`-X POST`) sends one of
them again, `<id>` being its `id` from the first. `$TOKEN` is an owner's or
admin's access token with its second factor proven.

### The expected status

A check passes when the status code of its answer is expected. A monitor's
`expected_status` lists status classes and specific codes, and an answer passes
when its code is in `codes` or its class is in `classes`
([ADR 0037](docs/adr/0037-check-outcomes-and-expected-status.md)). A new monitor
sent without it expects any 2xx: `{"classes": ["2xx"], "codes": []}`.

| `expected_status`                                                      | Passes        | Fails, `down` with `wrong_status` |
| ---------------------------------------------------------------------- | ------------- | --------------------------------- |
| `{"classes": ["2xx"], "codes": []}`, the default                       | 200, 204, 299 | 301, 404, 503                     |
| `{"classes": [], "codes": [200, 301]}`                                 | 200, 301      | 204, 302                          |
| `{"classes": ["2xx"], "codes": [301]}`: a login page that redirects    | 200, 204, 301 | 302, 401                          |
| `{"classes": ["2xx"], "codes": [404]}`: a lookup that may find nothing | 200, 404      | 410, 500                          |

- **"Alert on 503" needs nothing more**: with `2xx` expected a 503 is `down`, so
  three in a row (`PULSE_FAIL_THRESHOLD`) open an availability incident, and its
  alert goes out.
- **Any code from 200 to 599**, registered or not: Cloudflare's 522 is expected,
  or alerted on, like any other. At most 20 codes, counted as sent. **`1xx` is
  refused**, as a class and as codes 100 to 199: a final answer is never 1xx, so
  such a monitor would be down forever. An answer from 600 to 999 never passes.
- **Both lists in every write**, a `PATCH` included: the pair sent replaces the
  stored one. Repeats are removed and both lists are sorted; the answer shows
  what was stored.
- **A refused value is a 400 on `expected_status`** that names the list and the
  position: `{"expected_status": {"codes": {"1": ["Ensure this value is greater
  than or equal to 200."]}}}` for `"codes": [301, 102]`. A list left out answers
  `{"expected_status": {"codes": ["This field is required."]}}`, two empty lists
  `{"expected_status": {"non_field_errors": ["Expect at least one class or code."]}}`.
  The database refuses the same values (_Rules the database enforces_).
- **With `assertions`** the body decides and the status code is ignored, except
  from 600 to 999, always `down`. A body over 1 MiB, decompressed, fails them:
  a check reads no more than its first MiB ([ADR 0010](docs/adr/0010-check-deadline.md)).
- **Redirects are not followed**: a check sees the 3xx, so a URL that redirects
  expects `3xx` or its code.
- **A monitor from before** this was built expects exactly its one code, as a
  list: `{"classes": [], "codes": [301]}` for one that expected 301, so it passes
  and fails the same answers as before.

```bash
curl -X PATCH localhost:8100/t/my-team/monitors/<id>/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"expected_status": {"classes": ["2xx"], "codes": [301]}}'
```

`-X PATCH` changes only the fields sent, here the pair; `<id>` is the monitor's
`id`. It answers the monitor, with
`"expected_status": {"classes": ["2xx"], "codes": [301]}`.

### Slow responses

A correct answer can still be too slow. A check whose answer was expected but
came slower than the monitor's slow-response threshold is `degraded` instead of
`up`, and a run of them opens an incident of its own, of kind `latency`
([ADR 0038](docs/adr/0038-slow-responses-and-status-codes.md)).

- **The threshold is the monitor's, else its team's.** Anyone who may change a
  monitor sets its own `degraded_latency_ms`; the team's lead, an admin or the
  owner sets the team's default with `PATCH /t/<slug>/teams/<id>/`
  `{"degraded_latency_ms": 800}`. The monitor's wins; `null` clears either. A
  monitor in no team has only its own: there is no organization default. With
  neither, no check is `degraded` and no latency incident opens. Every monitor
  answer shows the one that applies, `"latency_threshold": {"ms": 800,
  "source": "team"}` (`source` is `monitor` or `team`), or `null`.
- **Below the timeout.** An answer after `timeout_s` is a `timeout`, `down`, and
  never slow, so a monitor's own threshold is from 1 to below `timeout_s` × 1000:
  5000 with `timeout_s` 5 answers 400
  `{"degraded_latency_ms": ["Must be below timeout_s × 1000 (5000)."]}`, and so
  does a `PATCH` that lowers `timeout_s` under the threshold. A team's default is
  1 to 29,999 ms; on a monitor whose timeout it is not below, it is shown in
  `latency_threshold` and never crossed.
- **`degraded` counts as up**: uptime does not move. The breakdown's
  `slow_percent` is its share of the correct answers.
- **N `degraded` checks in a row open a `latency` incident, and M `up` ones
  resolve it**, with the same `PULSE_FAIL_THRESHOLD` (3) and `PULSE_OK_THRESHOLD`
  (2) as availability. Its cause names the threshold: "3 checks in a row slower
  than 800 ms (team default)", or "(monitor)". Its alerts go where availability
  alerts go, with `"incident_kind": "latency"`. The two kinds open and resolve
  on their own, and both can be open at once.
- **`down` checks are left out**: the latency rule judges the answers among the
  same last max(N, M) checks and never reads further back. Slow, slow, timeout,
  slow, slow opens nothing; the next slow answer opens it, once the timeout has
  left the last three checks. A `down` check between fast answers does not stop
  them resolving it.
- **A new threshold applies from the next check on**; checks already made keep
  their outcome. An open latency incident whose threshold is removed resolves
  after M checks.
- **Maintenance acts on it as on availability** (_Maintenance windows_).

Try it on `flaky` (_flaky: a target you control_), made slower than one second:

```bash
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"name": "flaky", "url": "http://flaky:8000/", "team_id": null, "timeout_s": 5, "interval_s": 10, "is_public": true, "degraded_latency_ms": 1000}'
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "slow", "slow_seconds": 2}'
```

The first creates a public monitor of `flaky`, checked every 10 seconds, whose
own threshold is 1000 ms. The second makes `flaky` answer 200 after 2 seconds:
below the 5-second timeout, so expected and slow. About 30 seconds later (three
`degraded` checks) the status page shows it `degraded`, with the cause
`3 checks in a row slower than 1000 ms (monitor)`, and each of `my-team`'s
destinations gets an alert of the latency incident (none goes out while it has no
destination, _Alert destinations_); a webhook's, in the catcher at
http://localhost:8400/, has `"incident_kind": "latency"`:

```bash
curl -s localhost:8100/t/my-team/status | python3 -m json.tool
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "ok"}'
```

The second line makes `flaky` fast again: two `up` checks later the latency
incident resolves, a second alert goes out, and the page shows `up`.

### A monitor's breakdown

`GET /t/<slug>/monitors/<id>/breakdown/` counts a monitor's checks over the last
7, 30 or 90 days: by outcome, by status class and code, and by cause of failure,
with the uptime, the share run during maintenance, the share of correct answers
that were slow, and the p95 latency of every check and of correct answers only.
Every member of the organization may read it, as every monitor
([ADR 0036](docs/adr/0036-visibility-inside-an-organization.md)); what it counts
and why: [ADR 0038](docs/adr/0038-slow-responses-and-status-codes.md).

```bash
curl -s "localhost:8100/t/my-team/monitors/<id>/breakdown/?days=30" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

`<id>` is the monitor's `id`; `days` is `7`, `30` or `90`, 7 when left out, and
anything else answers 400. The URL is in double quotes because the shell reads
`?` and `&` itself. `python3 -m json.tool` prints the answer indented. For a
monitor checked every minute, it answers (each object on one line here):

```json
{
    "days": 30,
    "from": "2026-11-04T00:00:00Z",
    "to": "2026-12-04T00:26:44.294463Z",
    "checks": 43125,
    "outcomes": {"up": 42199, "degraded": 0, "down": 926, "invalid": 0},
    "uptime_percent": 97.85,
    "maintenance_percent": 1.08,
    "coverage_percent": 100.0,
    "hours_without_checks": 0,
    "slow_percent": 0.0,
    "status_classes": {"1xx": 0, "2xx": 40777, "3xx": 1422, "4xx": 74, "5xx": 425, "other": 73},
    "status_codes": [
        {"code": 200, "name": "OK", "checks": 40777},
        {"code": 301, "name": "Moved Permanently", "checks": 1422},
        {"code": 404, "name": "Not Found", "checks": 74},
        {"code": 502, "name": "Bad Gateway", "checks": 132},
        {"code": 503, "name": "Service Unavailable", "checks": 293},
        {"code": 999, "name": null, "checks": 73}
    ],
    "no_response": 354,
    "errors": {"timeout": 250, "connection_refused": 17, "dns": 87, "wrong_status": 572, "assertion_failed": 0, "blocked": 0, "tls": 0, "error": 0},
    "p95_latency_ms": {"all": 319, "passing": 319},
    "per_day": null
}
```

- **These are Pulse's own requests**, one every `interval_s`, from Pulse's host:
  not the error rate or the latency the service's users see. A 503 here means
  Pulse's request got a 503. At one check a minute an hour holds 60 checks, so
  the numbers show an endpoint failing more often or getting slower, and its
  trend; real traffic is in the service's own logs.
- `up`, `degraded` and `down` add up to `checks`. `invalid` counts the checks
  that judged nothing, because Pulse's own network failed at the same time
  ([ADR 0057](docs/adr/0057-pulse-side-network-failures.md)): they are in no
  other figure, as if no check had run. `uptime_percent` and
  `maintenance_percent` are the uptime endpoint's over the same window.
  `slow_percent` is the share of correct answers (`up` and `degraded`) that were
  `degraded`: slower than the monitor's threshold (_Slow responses_), so 0 for a
  monitor that has none.
- `coverage_percent` and `hours_without_checks` say how much of the window Pulse
  had a fresh result for (_Status page_, Coverage); with `per=day` each day has
  its own, so a gap shows on the day it happened.
- `status_classes` always has its six keys, summed from `status_codes`. `other`
  counts the codes from 600 to 999, which the standard does not define and which
  are always `down`. `status_codes` lists the codes received, whatever the
  outcome (a 503 that came after `timeout_s` is a `timeout` and still a 503),
  each with Python's name for it (`http.HTTPStatus`), or `null` for a code it
  does not name, such as 520 or 999. The text a server sends after its code
  (`503 Back Soon`) is never stored or shown.
- `no_response` counts the checks that got no code: no answer in time, DNS,
  refused, blocked, TLS. The six classes and `no_response` add up to `checks`.
  `errors` has every cause, 0 included.
- `p95_latency_ms.passing` leaves the failures out: during an outage `all` is
  about the timeout, while `passing` still says how fast the service answers
  when it does.
- Over 7 days the checks themselves are counted, and the p95s are exact. Over 30
  and 90 days, once the hourly roll-up has reached into the window, its rows are
  read with the checks not summed up yet (_Data retention_): the counts are the
  same, the window starts at the top of an hour (`from`), and the p95s are within
  5%. Hours summed up before codes and causes were kept, which only development
  and load-test databases have, count in `checks`, `outcomes`, the percentages
  and `p95_latency_ms.all`, but have no codes, causes or `passing` latencies: there
  the classes and `no_response` add up to less than `checks`.

With `per=day`, `per_day` lists every UTC day of the window, oldest first, each
with its checks, outcomes, classes, the p95 of its correct answers and its own
`coverage_percent` and `hours_without_checks`. The first
and the last are parts of days: the first starts at `from`, the last ends now. A
whole day with 0 checks is one Pulse did not check (the worker was stopped, or the
monitor did not exist yet). Without `per=day`, `per_day` is `null`.

```bash
curl -s "localhost:8100/t/my-team/monitors/<id>/breakdown/?days=7&per=day" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

Its last entry, today's so far:

```json
{
    "date": "2026-12-04",
    "checks": 25,
    "outcomes": {"up": 25, "degraded": 0, "down": 0, "invalid": 0},
    "status_classes": {"1xx": 0, "2xx": 24, "3xx": 1, "4xx": 0, "5xx": 0, "other": 0},
    "p95_latency_ms": {"passing": 322},
    "coverage_percent": 100.0,
    "hours_without_checks": 0
}
```

### Availability targets

A monitor or a team may have an availability target: the share of checks that
should be up, in percent. The reliability report (below) then says whether it was
met ([ADR 0060](docs/adr/0060-availability-targets-and-error-budgets.md)). It is
information for the organization, not a contractual SLA.

```bash
curl -X PATCH localhost:8100/t/my-team/monitors/5/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"availability_target": "99.9"}'
curl -X PATCH localhost:8100/t/my-team/teams/3/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"availability_target": 99.5}'
```

`-X PATCH` changes only the field sent; `5` is a monitor's `id`, `3` a team's.
Each answers the monitor or the team, with `"availability_target": "99.900"`.

- **No default.** Pulse sets none: a new monitor or team has `null` until someone
  sets one, and `null` clears it.
- **From 90 to 99.999, at most three decimals**, as a number or a string.
  Anything else is a 400 on the field, before the role is judged:
  `{"availability_target": ["Ensure this value is less than or equal to 99.999."]}`
  for 100, `"Ensure that there are no more than 3 decimal places."` for 99.9999.
  Postgres holds the same range (_Rules the database enforces_).
- **Who may set it**: whoever may change the monitor (a member of its team, its
  lead, an admin, the owner, or a key allowed to change it), or the team (its lead,
  an admin, the owner, or a key allowed to change it: an admin key, or the team's
  own `lead` key). `POST /t/<slug>/monitors/` takes it too; creating a team does
  not.
- **A monitor does not take its team's target.** A team's target judges the mean
  of its monitors; each monitor is judged only by its own.
- **Audited**: the change is in `monitor.updated` or `team.updated`, before and
  after, as `"99.900"`.

### The reliability report

`GET /t/<slug>/reliability/` answers, for each monitor, each team and the whole
organization, the share of checks that were up, how many were slow, how much time
was in maintenance or had no recent result, and the incidents, over the last 7, 30
or 90 days or a calendar month. It is the hand count acksession used to make for
its monthly reliability notes. Every member and every API key may read it; what it
counts and why: [ADR 0055](docs/adr/0055-reliability-reporting.md).

```bash
curl -s "localhost:8100/t/my-team/reliability/?month=2026-11&team=3" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

- `days` is `7`, `30` or `90`, 30 when neither it nor `month` is given: that many
  UTC days, today included up to now. `month` is `YYYY-MM`: the current UTC month
  (up to now) or one of the 12 before it. Not both; anything else answers 400 on
  that field, naming the months that may be asked for.
- `team` is a team's id: only that team's part, each of its monitors over its time
  in the team. `none`: the part of the monitors in no team. An id that is no team
  of this organization now answers 400.
- **Days and months are UTC**, for every organization (the owner's decision,
  2026-12-15): a team in UTC-8 sees November start on 31 October at 16:00.

What the figures mean:

- **Availability counts checks.** Of a monitor's checks outside maintenance that
  judged something (`judged_checks`), the share not `down`. `degraded` counts as
  up; `slow_percent` is the share of the passing ones that were `degraded`.
  `invalid` checks (ADR 0057) are in neither; they count in `invalid_checks`.
- `availability_ratio` is that share, from 0 to 1, never rounded.
  `availability_percent` is a string: floored to two decimals, `"99.99+"` above
  99.99% and below 100%, and `"100.00"` only when no judged check was down. Every
  other percent is floored to two decimals. A ratio is `null` with no judged check.
- **A team's and the organization's availability is the mean of their
  monitors'**, each monitor counting once whatever its interval, so a monitor
  checked every 30 s does not outweigh one checked every 5 minutes. The slow
  share is a mean of monitors too; `maintenance_percent` and `coverage_percent`
  are pooled over monitor-hours. `worst_monitor` is the one with the lowest
  availability.
- **Time without checks is never up.** `coverage_percent` is the share of the
  monitor-hours alive outside maintenance that had a recent result, as the uptime
  endpoint judges it (_Status page_, Coverage), and `hours_without_checks` the
  rest. `low_coverage` is true below `PULSE_LOW_COVERAGE_PERCENT` (90), or with no
  hour to judge, and `notes` names each such monitor and team.
- **Each monitor over its own lifetime**: from its creation, to its deletion if it
  was deleted (with `deleted_at`). A deleted monitor still counts for the time it
  existed, after its purge too: its figures and incidents stay, its name and its
  target do not (`name` and `target` null; a note says a monitor without a name
  was purged; [ADR 0059](docs/adr/0059-purge.md)).
- **The past stays with the team of the time.** A monitor moved from ERP to Web
  on 14 November counts in ERP until then and in Web after, checks by the hour and
  incidents by the moment they opened; in the organization it counts once. `team`
  on a monitor is the last team it has figures in for the period. A team the
  monitor left keeps the incidents opened in it, and is listed for them even with
  no monitor-hour in the period (`monitors` 0).
- **Incidents** are given per kind. `count` is those open at any time in the
  period, `open` those still open at its end; `total_seconds` and
  `longest_seconds` their time inside it, in monitor-seconds (two monitors down
  for an hour make two hours). `recovered` and `closed_by_deletion` ended in the
  period, and `mean_seconds_to_resolve` is the mean whole length of the
  recovered ones.
- **Targets** (_Availability targets_): a team or a monitor with one has
  `target`, else `null`. `met` is true when the exact availability ratio is at or
  above the target, so exactly at it is met, and false below. Below the coverage
  line, or with no judged check, there is no verdict: `met` is `null` and
  `reason` is `"insufficient_coverage"`; a missed target there is no verdict
  either. The organization has no target.
- **The error budget** is the share of judged checks the target allows down,
  100 − target: 0.1% for 99.9. `budget_used_percent` is the share down as a
  percent of it, above 100 when overspent, and `budget_percent_left` is
  100 minus it, negative when overspent; used is rounded up and left down, so the
  two add up to 100. A monitor's budget is also in minutes of the hours it was
  observed (with a recent result, outside maintenance): `budget_minutes` is the
  allowed share of them, rounded down, `down_minutes` the down share, rounded up,
  and `unobserved_minutes` the hours without checks × 60, outside the budget. A
  month of 30 days fully covered, with 0.05% of checks down against 99.9: met,
  21.6 of 43.2 minutes, 50% used. These minutes are not incident time. A team's
  budget is in percent only: its availability is the mean of its monitors', so it
  has no minutes that agree with its verdict; each monitor shows its own.
- **The target set now judges every period**: targets have no history, so
  changing one changes the verdict of past months (the figures stay). The audit
  log keeps each change. A missed target is information, not a contractual SLA.
- `notes` says these rules in sentences, then each low coverage, then how many
  monitors were in no team for part of the period.

Complete days are read from each monitor's daily figures (_Data retention_), and
the days not stored yet, today's and until about 00:10 UTC yesterday's, are
computed by the same statement, so a day reads the same either way. Up to three
days not stored yet are computed in the request; when more are missing (in the
hours after the upgrade, while the roll-up stores 400 days oldest first, or after
the hourly job stopped) the answer is 503 with `Retry-After: 900` until it has
stored them. A month older than the daily figures kept (`PULSE_DAILY_ROLLUP_DAYS`)
answers 400. Over 500 monitors, 30 days took 0.25 s and 90 days 0.4 s on a
development laptop.

### Incidents and flap protection

Every check result feeds a small state machine (`monitors/incidents.py`):

- No open incident and the last **N** checks all failed → open an incident.
- Open incident and the last **M** checks all passed → resolve it.
- Anything else (a single failed check between successes, not enough checks yet)
  → nothing. Networks blip; alerting on every blip trains people to ignore alerts.
- A monitor never has two open incidents of the same kind: the state machine won't
  ask for one, and the database forbids it anyway (see _Rules the database enforces_).
  Incidents carry a `kind`: `availability`, opened by failed checks, or `latency`,
  opened by slow answers (_Slow responses_). The same state machine runs once per
  kind, over the same last checks; for `latency`, a failed check is a `degraded`
  one, and `down` checks are left out.

N and M are settings: `PULSE_FAIL_THRESHOLD` (default 3) and `PULSE_OK_THRESHOLD`
(default 2). The decision function is pure (no Django, no database) and takes the
recent results plus the current state; `incident_rules.evaluate_incidents()` loads those
from Postgres, calls it, and applies the answer.

#### Choosing N and M

The number that matters is not N itself but **time to detect = N × `interval_s`**:
with the defaults and a 30 s interval, Pulse needs 90 s to open an incident and
60 s to resolve one. At a one-hour interval the same three checks take 3 hours, at
24 hours (the largest `interval_s`) 3 days: above about an hour, an outage takes
long to be noticed. 3-then-2 is not derived from our targets; it is the shape most
systems default to. HAProxy health checks default to `fall 3` / `rise 2`, and three
consecutive failures is also the default for Kubernetes probes (`failureThreshold`),
AWS Route 53 health checks (`FailureThreshold`, 3 × 30 s: the same 90 s) and
UptimeRobot. One failed check is noise (Azure reports that about 80% of single
failures disappear on retry), so two is the minimum debounce and three adds a margin.

Both settings must be between 1 and 10, the cap Route 53 and ALB use. A larger N
does not make detection safer: `decide()` needs N *consecutive* failures, so a
target that flaps would never open an incident at all. The bound is enforced by a
Django system check (`core/system_checks.py`, error id `pulse.E001`) that runs on
`manage.py check`, `migrate_all` and `runserver`, and every time `api`, `worker`,
`deliveries`, `scheduler` or `beat` starts: each exits with the check's message instead of silently muting a
monitor, also after `docker compose up -d` with an edited `.env`, which recreates
the containers and runs no `migrate_all`
([ADR 0032](docs/adr/0032-settings-checks-at-start.md)). To detect slower, raise
`interval_s` instead, up to 86,400 s.

Both must also fit in the raw checks kept. `decide()` reads raw checks only, and
those are kept `PULSE_RAW_CHECK_DAYS` days (7), so a monitor checked once a day
never has more than seven or eight of them. With `PULSE_FAIL_THRESHOLD=10` such a
monitor would never open an incident, and its status page would show `up` through
the whole outage; with `PULSE_OK_THRESHOLD=10` its incident would never resolve.
So the same startup check refuses a threshold when it × 86,400 s (the longest
`interval_s`) is more than `PULSE_RAW_CHECK_DAYS` days (`pulse.E014`): with the
default 7 days, each threshold is at most 7. The message names the setting and both ways out:

```text
?: (pulse.E014) PULSE_FAIL_THRESHOLD=8 is more checks than PULSE_RAW_CHECK_DAYS=7 days safely keep for a monitor checked every 86400 s (the longest interval_s): that monitor might never open an incident.
	HINT: Set PULSE_FAIL_THRESHOLD to 7 or less, or PULSE_RAW_CHECK_DAYS to 8 or more.
```

8 is refused although it often works: eight daily checks span exactly seven days,
and the hourly delete cuts at the top of the hour, so the oldest survives only
when the newest check is on time. [ADR 0004](docs/adr/0004-incident-detection.md)
has the timeline, the options and when to revisit them.

**Reading time to detect.** Every monitor answer shows `time_to_detect_s` and
`time_to_resolve_s`. `time_to_detect_s` is about the longest an outage goes
unnoticed: the outage starts somewhere between two checks, so the incident opens
between (N − 1) and N intervals after it began, plus the last check's own time (up
to `timeout_s`) and up to 10 s waiting for the scheduler's tick. Acme's 10 s monitor
answers 30: Acme hears within about half a minute. Globex's daily monitor answers
259,200: an outage can go three days unnoticed. Pulse accepts that on purpose, the
customer chose the interval, and the number makes the choice visible. To shorten
it, lower `interval_s`. `time_to_resolve_s` reads the same way for the time an
incident stays open after the URL is back.

The values are a starting point, to be tuned from real incidents. `opened_at`,
`resolved_at` and the check history give the signals; each one points at one knob:

| Symptom in the data                                          | Diagnosis                            | Knob                                   |
| ------------------------------------------------------------ | ------------------------------------ | -------------------------------------- |
| Many incidents resolve almost as soon as they open           | N too low, or `timeout_s` too tight  | raise N, or lengthen `timeout_s` first |
| Long gap between the first failed check and the incident     | N too high for the interval          | lower N, or shorten `interval_s`       |
| Incidents reopen within minutes of resolving                 | M too low                            | raise M                                |
| Incident stays open while checks have been green for a while | M too high                           | lower M                                |
| Some monitors too noisy, others too quiet                    | global knobs don't fit every target  | per-monitor overrides (not built yet)  |

Nobody auto-tunes these counts: adaptive products (Datadog anomaly monitors,
Dynatrace baselining) learn *metric* baselines and need weeks of history. Sources:
[HAProxy health checks](https://www.haproxy.com/documentation/haproxy-configuration-tutorials/reliability/health-checks/),
[Kubernetes probes](https://kubernetes.io/docs/concepts/workloads/pods/probes/),
[Route 53 HealthCheckConfig](https://docs.aws.amazon.com/Route53/latest/APIReference/API_HealthCheckConfig.html),
[ALB health checks](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/target-group-health-checks.html),
[Google SRE Workbook, Alerting on SLOs](https://sre.google/workbook/alerting-on-slos/).

### Deleting a monitor

`DELETE /t/<slug>/monitors/<id>/`, by whoever may delete it (its team's lead, an
admin or the owner), answers 204. The monitor is not erased:

- From the commit on it is gone from every answer: its detail and every
  `/monitors/<id>/...` route answer 404, the list and its filters leave it out,
  and so do the status page and `status/live`. It is never checked again, and a
  check already running saves nothing.
- Its checks, hourly rows, incidents and alerts stay, with the monitor, until its
  `purge_after`: `deleted_at` plus `PULSE_GRACE_DAYS` days (default 7), stored when
  it is deleted, so changing the setting later changes nothing already deleted.
  Until then it can be restored (_Restoring a deleted monitor_). The night after,
  the purge removes it for good, keeping its daily figures for the reliability
  report and its delivery history, stripped of content (_The purge_).
- Its name is free at once: `POST /monitors/` with the same name answers 201.
- An incident open at that moment ends as `closed_reason: monitor_deleted`, never
  `recovered`: the outage did not end, monitoring did. `resolved_at` is the
  deletion time. Each destination told the incident opened gets one
  `incident.closed` (_Alerts_); an `opened` not yet tried is never sent.
- A second `DELETE` answers 404.

Deleting a monitor is not a way to remove a secret from its URL: the URL stays in
the database until the purge, and in backups after it. Rotate the token
([SECURITY.md](SECURITY.md), "In a monitor's URL"). How deletion works, and what
the previous release does while a release rolls:
[ADR 0048](docs/adr/0048-soft-deleted-monitors.md).

### Restoring a deleted monitor

`GET /t/<slug>/monitors/deleted/` lists the deleted monitors that can still be
restored, newest deletion first, to every member, as the monitor list does. Each
has the monitor's fields plus `deleted_at` and `purge_after`; `next_check_at` is
null. It pages with `limit` and `offset` only.

`POST /t/<slug>/monitors/<id>/restore/`, by whoever may delete it, answers 200
with the monitor, live again until its `purge_after`. No body; one sent is
ignored.

- Its checks, hourly rows, incidents and uptime are as they were. An incident its
  deletion closed stays closed with `closed_reason: monitor_deleted`. Only checks
  made since the restore count toward a new incident: if the target is still
  down, it takes `PULSE_FAIL_THRESHOLD` failed checks (3 by default) to open one,
  as for a new monitor. Uptime still includes the checks from before.
- It is checked again at the next tick. A public monitor is back on the status
  page with the incidents it had there.
- It comes back in its team. If that team was deleted meanwhile, it comes back at
  organization level, and then only the owner and admins may restore it.
- 404 for a monitor that is live, unknown, or past `purge_after`, and for a second
  restore. 409 when a live monitor took its name: rename that one first, then
  restore. The order is 404, then 403 (the role's `role_not_allowed`, then, for
  the owner or an admin, `mfa_required` or `mfa_enrollment_required`), then 409.

### Which endpoints are idempotent

Idempotent means calling it twice leaves the system in the same state as calling it once.

Monitor, team, invite, member, ownership, API key, destination and delivery paths are under `/t/<slug>/`.

| Endpoint                                      | Idempotent?    | Why                                                                                                                                                                        |
| --------------------------------------------- | -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET` (all)                                   | yes            | reads only, changes nothing                                                                                                                                                |
| `PATCH /monitors/<id>/`                       | yes            | it sets fields to values; setting `timeout_s` to 10 twice still leaves 10                                                                                                  |
| `DELETE /monitors/<id>/`                      | yes            | after the first call the monitor is gone, and a second call changes nothing. The _response_ differs (204, then 404), but idempotency is about the effect, not the response |
| `POST /monitors/<id>/restore/`                | yes            | after the first call the monitor is live; a second answers 404 and changes nothing                                                                                         |
| `DELETE /t/<slug>/`                           | yes            | after the first call the organization is deleted; a second answers 404 and changes nothing: `purge_after` keeps the first deletion's time                                   |
| `POST /me/organizations/<slug>/restore`       | yes            | after the first call the organization is back; a second answers 404 and changes nothing                                                                                    |
| `POST /monitors/`                             | no             | each call tries to create a new monitor (the second one gets 409 only because names are unique)                                                                            |
| `POST /monitors/<id>/check/`                  | no             | each call makes a new request to the target and records a new result                                                                                                       |
| `POST /invites/`                              | no             | each call makes a new invite with a token of its own, and each works until used, revoked or expired: after a lost answer, revoke the extra one                             |
| `DELETE /invites/<id>/`                       | yes            | after the first call the invite is revoked; a second answers 404 and changes nothing                                                                                       |
| `POST /invites/<id>/resend/`                  | no             | each call makes a new token and mails it, and the one before stops working; at most `invite_resends_per_hour` a clock hour                                               |
| `PATCH /members/<id>/`                        | yes            | it sets the role; the same role again changes nothing                                                                                                                      |
| `POST /ownership/`                            | yes, in effect | after the first call the other admin is the owner; a second answers 403 `role_not_allowed`, since you are no longer the owner, and changes nothing                      |
| `POST /teams/`                                | no             | each call tries to create a new team (the second one gets 409 only because names are unique, ignoring case)                                                                |
| `PATCH /teams/<id>/`                          | yes            | it sets the name, the default threshold and the availability target; the same values again leave them                                                                    |
| `DELETE /teams/<id>/`                         | yes            | after the first call the team is gone; a second answers 404 and changes nothing                                                                                            |
| `PUT /monitors/<id>/team/`                    | yes            | it sets the monitor's team; the same team again writes nothing                                                                                                             |
| `POST /teams/<id>/members/`                   | yes, in effect | the person is in the team after the first call; a second answers 409 and changes nothing, even with another role (`PATCH` changes a role)                                  |
| `PATCH /teams/<id>/members/<membership id>/`  | yes            | it sets the role; the same role again changes nothing                                                                                                                      |
| `POST /destinations/`                         | no             | each call tries to make a new destination (the second one gets 409 only because names are unique among live destinations), and each new one is tested once |
| `PATCH /destinations/<id>/`, `?confirm=true` too | yes          | it sets fields; the same values again write nothing, and `?confirm=true` only lets a new address through while incidents are open |
| `DELETE /destinations/<id>/`, `?confirm=true` too | yes         | after the first call it is deleted; a second answers 404 and changes nothing: `purge_after` keeps the first deletion's time |
| `POST /destinations/<id>/restore/`            | yes            | after the first call it is live; a second answers 404 and changes nothing |
| `POST /destinations/<id>/ping/`               | no             | each call sends a new test, with a new `delivery_id`; at most one a clock minute and ten a clock hour |
| `POST /deliveries/<id>/retry/`                | no             | the first call starts a new cycle of attempts; a second answers 409 while that cycle runs (`in_progress`) or once it was sent (`already_sent`), but starts another after it failed again. The same `webhook-id` lets a receiver drop a repeat |
| `DELETE /teams/<id>/members/<membership id>/` | yes            | after the first call they are out of the team; a second answers 404 and changes nothing                                                                                    |
| `POST /api-keys/`                             | no             | each call makes a new key, and each works until revoked or expired: after a lost answer, revoke the extra one, found by its name in the list                               |
| `DELETE /api-keys/<id>/`                      | yes            | after the first call the key is revoked; a second answers 204 and changes nothing: `revoked_at` keeps the first time                                                       |

## Database

Postgres, through the Django ORM, with one schema per organization
([ADR 0026](docs/adr/0026-schema-per-tenant.md)). `public` holds what is shared:
`users`, `organizations` and `memberships` (who is in which organization, with
which role); each account's `sessions`, `refresh_tokens`, `account_events`,
`password_resets`, `recovery_proofs`, `mfa_factors` and `mfa_recovery_codes`;
`invites`, `schema_releases` (the release that last migrated each schema),
`operator_events` (the operator log), `outgoing_mail` (what was sent through the
relay), and Django's own tables. Each
organization's schema, `org_` and the organization's integer id (for example
`org_17`), holds
its `teams` and `team_members` (who is in which team, as `lead` or `member`), its
`monitors` (each in at most one team; `team_id` empty: the organization's own),
`checks` (one row per check result), `check_hours`, `check_days` (each monitor's
daily figures, _Data retention_), `incidents`
(one row per outage; `resolved_at` is empty while it's open), `alerts`, `monitor_team_periods` (which team each monitor was in, and when: written
by a trigger on `monitors` whenever a monitor is created or its team changes,
whoever writes it, [ADR 0055](docs/adr/0055-reliability-reporting.md)),
`purged_monitors` and `incident_summaries` (what the purge keeps of a monitor and
its incidents for the reliability report, _The purge_), `api_keys`,
`audit_events` (_What is recorded_), and its `destinations`, `notifications`,
`deliveries` and `delivery_attempts` (_Alert destinations_). A new
organization's schema is a copy of `tenant_template`, which `migrate_all` keeps
migrated. `monitors.contact_id` and `team_members.membership_id` hold ids of
`public.memberships` without a foreign key, since none crosses schemas: the
services check them ([ADR 0026](docs/adr/0026-schema-per-tenant.md)).

The integer id stays inside the database: everything Pulse shows or sends names
an organization by its public id (`organization_id`, a random UUID) and its slug
([ADR 0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md)). In `psql`,
this finds the schema by the slug, prints it and puts it on the search path:
`SELECT set_config('search_path', schema_name, false) FROM organizations WHERE slug = 'my-team';`
(`\dn` lists the schemas). The SQL below assumes it.

| Command (prefix with `docker compose exec api`) | What it does                                                                                                  |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `python manage.py migrate_all`                  | apply all migrations: `public`, then the template, then every organization (on an empty database: creates every table and index), once no organization holds what a migration would refuse (`--preflight` runs only that check). Never plain `migrate`: it skips the template, and it does not refuse a database from before organizations |
| `python manage.py makemigrations`               | generate a migration after changing `models.py`                                                               |
| `python manage.py sqlmigrate monitors 0002`     | show the SQL a migration will run                                                                             |
| `python manage.py seed_checks`                  | insert 500,000 fake checks for 10 `seed-N` monitors, in no team and with no contact, over the last 90 days, in `acme` (`--org`, `--count`, `--monitors` to change). The organization must exist: `make seed` first |

Change the schema only through migrations, never by hand in `psql`, so every
database ends up identical.

Open a SQL shell: `docker compose exec postgres psql -U <user> <db>`.

## Backups

The `backup` service dumps the whole database with `pg_dump --format=custom` at
02:00 UTC, then every `PULSE_BACKUP_INTERVAL_HOURS` (24), while Pulse runs, and
keeps the newest dump at least `PULSE_BACKUP_KEEP_DAYS` (7) days older than the
latest one, and every dump after it: 8 daily dumps by default
([ADR 0029](docs/adr/0029-backups.md)). Its image is built from `postgres:16`, the
same major version as `postgres`, so its `pg_dump` and `pg_restore` match the
server. How to restore: [docs/RESTORE.md](docs/RESTORE.md).

- **What can be lost.** Everything written since the newest dump whose off-site
  copy was uploaded and checked (below): about one interval, a day by default,
  an hour in production (`.env.production.example`, the RPO proposed in
  [ADR 0052](docs/adr/0052-offsite-backups.md)). A shorter interval loses less and
  dumps more often. At hourly, `PULSE_BACKUP_KEEP_DAYS=7` keeps about 169 dumps on
  the disk (169 times a dump's size); acksession may lower it, since the off-site
  copy holds 35 days.
- **Where the dumps are.** In the `backups` volume, mounted only by `backup`, each
  named by its UTC start time (`pulse-20261125T020000Z.dump`), mode 0600 in a
  directory only the service's user can open: a dump holds every organization's
  data and every password hash. The keys in `.env` (`PULSE_JWT_SECRET`,
  `DJANGO_SECRET_KEY`, `PULSE_SECRETS_KEY`) are never in a
  dump, and the backup container never receives them; keep a copy of them apart
  from the dumps. Without `PULSE_SECRETS_KEY` a restored database's webhook and
  Slack destinations cannot be read (_The secrets key_).
- **Locally the copy is on the same disk** as the database, so a lost disk takes
  both. `make backup-export DIR=<folder>` copies the dumps into a folder by hand,
  and `make backup-import` brings one back; the off-site copy below is automatic.
- **A dump** is written under a temporary name and renamed when complete, so a
  file named `.dump` is always whole. Older dumps are removed only after a newer
  one succeeded, and the newest is never removed. A failed dump, or one still
  running after 3 hours, is logged at `ERROR` with its reason, its partial file
  removed, the last good one kept, and it is tried again every 15 minutes until
  the next slot. One line per dump: its file, size and duration. If the service
  was not running at a slot (a laptop asleep at 02:00), or its last dump failed,
  it dumps when it starts.
- **When dumps fail.** `docker compose ps` shows `backup` as `unhealthy` 3 minutes
  after a dump fails, until one succeeds, and when no dump was made for two
  intervals while it ran (the schedule is stuck, waiting on a restore, say).
  `docker compose exec backup python3 backup.py health` says which, and names the
  last good dump. A failed `make backup` counts too: run it again once its cause
  is fixed. When the service starts after a failure it tries again at once, and
  is healthy while it does. If it stops on an error it is started again, and
  shows as `Restarting`. Nothing outside Docker is told yet.
- **What a dump costs.** It reads every table, so it takes as long as the data
  takes to read: 0.7 s for 8 MB (500,000 checks) on a laptop, and `make
  restore-check` of that dump 2.3 s. Requests, checks and signups go on during it.
- **Locks.** A dump holds a share lock on every table and sequence until it ends:
  34 per organization (its 18 tables, `django_migrations` included, and 16
  sequences) and 232 more, for `public`, the template and Postgres's catalog.
  Measured on 2026-12-17 with the dump held on its output (Postgres 16): 266 locks
  with one organization, 606 with eleven. Postgres has `max_locks_per_transaction`
  times `max_connections` lock slots for the whole server, 6,400 by default, about
  180 organizations. `compose.yaml` runs `postgres` with
  `max_locks_per_transaction=512`: 51,200 slots, about 1,500 organizations, for
  20 MB of shared memory. Every session's locks share those slots, so raise it well
  before a dump's count (34 per organization, plus 232) nears them; the new value
  takes effect when `postgres` restarts. Each new table or sequence in an
  organization's schema adds one lock per organization: measure again then
  (ADR 0029, amended 2026-12-17).
- **What waits on a dump.** Only a migration that changes a table, and everything
  queued behind it on that table. So `migrate_all` gives up on a lock after 5 s
  (`MIGRATE_LOCK_TIMEOUT_MS`), naming the schema it was migrating, and is run again
  after the dump; the hourly roll-up gives up on an organization after 1 s
  (`ROLL_UP_LOCK_TIMEOUT_MS`), logs it at `WARNING` with its slug and public id,
  and the next hour
  catches it up.
- **What a restore brings back.** The whole database (Pulse stopped), or one
  organization whose schema is gone, named by its public id and shown as a plan
  before anything changes (Pulse running). A dump older than a deletion brings the
  deleted data back. Public ids come back as they were. Every restored sequence
  moves a million ids ahead, so ids handed out after the dump are not handed out
  again: a heuristic, which fails only if more than that many were handed out in
  between. After a full restore, `make restore-clear-redis` empties the task queue
  and the cache before `make up`. The steps: [docs/RESTORE.md](docs/RESTORE.md).
- **What is dumped.** Pulse's database (`POSTGRES_DB`): `public`, the template and
  every organization's schema. Not `pulse_loadtest`, and not the test databases.

### The off-site copy

When `PULSE_BACKUP_OFFSITE_REPOSITORY` is set in `.env.backup`, the `backup`
service copies each dump with [restic](https://restic.net) to storage in another
place, encrypted before it leaves (AES-256, every byte authenticated when read
back), and keeps 35 days of copies there
([ADR 0052](docs/adr/0052-offsite-backups.md)). `.env.backup` is read by `backup`
alone: `api`, `worker`, `deliveries`, `scheduler` and `beat` never get the copies' secrets. Its template,
`.env.backup.example`, names each variable; until the repository is set, nothing
leaves the server and `backup.py health` says `off-site copy off`.

**The storage: the operator's choice.** Pulse picks no provider and needs none in
particular: off-site is off until a repository is set, and keeping it off is a
choice too (the dumps then go with the disk). The address may be any remote kind
restic supports (`rest:`, `s3:`, `sftp:`, `b2:`, `azure:`, `gs:`, `swift:`); a
local path or `rclone:` turns `backup` unhealthy at start, naming the variable;
the local dumps go on. The storage's credentials go in
`.env.backup` under restic's own names with `PULSE_BACKUP_OFFSITE_` in front
(`.env.backup.example` lists them per kind). Three common setups:

| Setup | Gives | Costs |
|---|---|---|
| **restic's rest-server with `--append-only`**, on a machine you run elsewhere. Address `rest:https://<user>:<password>@<host>/<folder>/` | the server can neither delete nor overwrite a copy, whatever it holds; nothing to buy | a machine to run, patch and watch; pruning runs there, so set `PULSE_BACKUP_OFFSITE_KEEP_DAYS=0` |
| **S3-compatible object storage** in another account or at another provider than the host's. Address `s3:https://<endpoint>/<bucket>/<folder>` | nothing to run; durability is the provider's | a bill; the protection is the bucket's settings below, which Pulse cannot check; an intruder can hide objects behind delete markers, brought back by hand |
| **An SSH server you run elsewhere** (`sftp:`). Address `sftp:<user>@<host>:/<folder>` | any machine with SSH; nothing to buy | the server's account can delete and overwrite: an intruder on the Pulse host can erase the copies unless that machine snapshots its disk on its own |

For S3-compatible storage, the bucket needs versioning on, Object Lock on with a
default retention in compliance mode of at least `PULSE_BACKUP_OFFSITE_KEEP_DAYS`
+ 7 days (42), and a lifecycle rule that expires noncurrent versions after that
retention. Never a rule that deletes current objects by age: a restic repository
shares its data between copies, and such a rule corrupts it. The server's key may
`s3:PutObject`, `s3:GetObject`, `s3:ListBucket` and `s3:DeleteObject` (which only
adds a delete marker) on that bucket, and nothing else: no
`s3:DeleteObjectVersion`, no `s3:BypassGovernanceRetention`, no bucket, lifecycle
or lock configuration. restic must delete its own lock files, so a key that cannot
delete at all does not work.

For SFTP, `PULSE_BACKUP_OFFSITE_SSH_KEY` holds the private key and
`PULSE_BACKUP_OFFSITE_SSH_KNOWN_HOSTS` the server's `known_hosts` line, checked
against the server itself: a server with another host key is refused.

Then, on the host: fill `.env.backup`, keep it with `.env` in the secret store (and
a sealed copy apart from the server and the backups: without the repository's
password no copy can ever be read), run `make backup-offsite-init` once, and
`make up` to restart `backup` with it. A machine that rehearses a restore sets
`PULSE_BACKUP_OFFSITE_FETCH_ONLY=true`, so it never writes to production's copies,
and uses a login that cannot change them where the storage has one (an S3 key with
get and list only): docs/RESTORE.md, H1 and H2.

`.env.backup` holds `PULSE_BACKUP_OFFSITE_*` settings only: one of Pulse's keys
there (`PULSE_SECRETS_KEY`, `PULSE_SECRETS_KEY_PREVIOUS`, `DJANGO_SECRET_KEY`,
`PULSE_JWT_SECRET`, `PULSE_WEBHOOK_SECRET`, `PULSE_EMAIL_PASSWORD`) would sit beside
the dumps it opens, and is refused. A setting in `.env.backup` that cannot work (an
unknown name, a missing password or key, a kind Pulse refuses, one of Pulse's keys)
stops only the off-site copy: the dumps and the
restores go on, `backup` turns unhealthy naming the variable, and the off-site
commands refuse.

- **What is copied, and when.** After every dump attempt, each local dump not
  there yet, newest first, under the dump's own time, then `restic check`. The
  newest dump whose copy passed is recorded in `/backups/.offsite`. Copies older
  than `PULSE_BACKUP_OFFSITE_KEEP_DAYS` before the newest are forgotten and their
  space freed, at most once a day. A copy never touches a local dump and never
  delays the next one: anything still running at the next slot is stopped and goes
  on after that dump.
- **When copies fail.** `backup` turns `unhealthy` 3 minutes after a copy fails,
  until one succeeds, and when no copy was checked for the interval plus 2 hours
  (26 hours daily, 3 hours hourly) while it ran. A failed copy is tried again every
  15 minutes, without a new dump. When the storage cannot be reached, restic keeps
  trying for up to 15 minutes before it fails (restic 0.20 has no option to
  shorten that), so this shows about 18 minutes after the storage went away. A
  wrong password, a missing or damaged repository fail at once. `docker compose exec backup python3 backup.py
  health` names the newest checked copy, or why copies fail. A failed prune is
  logged and shown there too, but leaves the service healthy: the copies are still
  fresh; the storage grows. DEBUGGING.md, _Backups unhealthy: the off-site copy_,
  gives each reason with its fix. Nothing outside Docker is told yet: ticket 39
  publishes `.offsite`'s fields as a metric with an alert rule.
- **Seeing and fetching them.** `make backups-offsite` lists the copies;
  `make backup-offsite-fetch FILE=<dump|latest>` brings one into the `backups`
  volume, whole or not at all, for `make restore-check` and the restores.
  `make backup-offsite-check` runs the same `restic check` as each copy (it takes
  the repository's exclusive lock while it runs, so copies wait for it), and
  `make backup-offsite-unlock` removes the locks restic counts stale; each copy
  also removes them before it starts, since restic never steps over a lock,
  however old. None needs the database running.
- **What it costs.** A custom-format dump is already compressed, so copies barely
  share data: the repository holds about one dump per copy kept. Hourly for 35
  days is about 840 copies, 42 GB at 50 MB a dump, plus the versions the lock
  keeps. Each copy is also read back once by its upload's `check` (the index and
  the file list, not the data).
- **What the server can do to them.** Read them: it holds the password, as it holds
  the database. Depending on the storage chosen: nothing more on an append-only
  rest-server; on S3-compatible storage, hide objects behind delete markers or
  write new versions over the repository's files, which the operator undoes with
  the provider's version tools (docs/RESTORE.md), but never destroy a locked
  version; on an SSH server, delete them.

### Uptime query and its index

`GET /t/<slug>/monitors/<id>/uptime/` runs a single aggregate query; no check rows are
loaded into Python. A second read-only statement gives its coverage
(`uptime.COVERAGE`, _Status page_), one row per day. The SQL and the plans below
were measured when the index was added (migration `monitors.0002`), when a check
still had an `ok` column; that column is gone (`monitors.0020`), and today's query
counts `outcome` instead, as `make explain` shows, on the index
`checks_monitor_checked_outcome` (ARCHITECTURE.md, _Data model_). The SQL the ORM
generated then (`<since>` = now − days):

```sql
SELECT AVG(("checks"."ok")::integer) AS "up_ratio",
       percentile_cont(0.95) WITHIN GROUP (ORDER BY "checks"."latency_ms") AS "p95_latency_ms",
       COUNT(*) AS "checks"
FROM "checks"
WHERE ("checks"."checked_at" > <since> AND "checks"."monitor_id" = 4)
```

`EXPLAIN ANALYZE` on 500,000 seeded checks, 7 days, one monitor (3,899 matching rows):

**Before** (no index on `checks`):

```
Aggregate  (cost=9311.88..9311.89 rows=1 width=48) (actual time=10.646..12.674 rows=1 loops=1)
  ->  Gather  (cost=1000.00..9263.08 rows=3904 width=13) (actual time=0.316..12.178 rows=3899 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        ->  Parallel Seq Scan on checks  (cost=0.00..7872.68 rows=1627 width=13) (actual time=0.015..8.429 rows=1300 loops=3)
              Filter: ((monitor_id = 4) AND (checked_at > (now() - '7 days'::interval)))
              Rows Removed by Filter: 165367
Planning Time: 0.219 ms
Execution Time: 12.712 ms
```

**After** (index on `(monitor_id, checked_at)`, migration `0002`):

```
Aggregate  (cost=4087.75..4087.76 rows=1 width=48) (actual time=4.413..4.414 rows=1 loops=1)
  ->  Bitmap Heap Scan on checks  (cost=104.44..4038.95 rows=3904 width=13) (actual time=0.481..3.910 rows=3899 loops=1)
        Recheck Cond: ((monitor_id = 4) AND (checked_at > (now() - '7 days'::interval)))
        Heap Blocks: exact=2447
        ->  Bitmap Index Scan on checks_monitor_checked_idx  (cost=0.00..103.47 rows=3904 width=0) (actual time=0.321..0.321 rows=3899 loops=1)
              Index Cond: ((monitor_id = 4) AND (checked_at > (now() - '7 days'::interval)))
Planning Time: 0.262 ms
Execution Time: 4.482 ms
```

Without the index, Postgres reads all 500,000 rows and throws away 496,000 of them;
with it, Postgres jumps straight to the 3,899 rows for that monitor and time range,
so the query went from 12.7 ms to 4.5 ms.

Why this index: `monitor_id` comes first because the query filters it by equality,
then `checked_at` because it's a range. Because it starts with `monitor_id`, it also
covers lookups by monitor alone, so `checks.monitor` has no separate foreign-key
index (`db_index=False`). Most of the remaining time is fetching the matching rows
(`Heap Blocks: 2447`), because seeded rows are scattered randomly across the table.

That remaining time is what the load test on D10 ran into. The index then also
carried `ok` and `latency_ms` (`INCLUDE`, migration `0011`), the only two columns
the query aggregated, so Postgres answers it from the index without visiting the
table: an index-only scan. On 4.7 million checks, 30 days of one monitor went from
about 8,200 pages read and 50 ms to about 50 pages and 1.5 ms. The measurements
are in [LOADTEST.md](LOADTEST.md), the alternatives in
[ADR 0022](docs/adr/0022-uptime-covering-index.md).

Since migration `0019` the index is `checks_monitor_checked_outcome` and carries
`outcome`, `latency_ms` and `during_maintenance`: the query counts the `down`
checks and those run during maintenance instead of averaging `ok`, still from the
index alone (0.34 ms for a week of one monitor among a million checks), and a test
asks Postgres for that plan ([ADR 0022](docs/adr/0022-uptime-covering-index.md),
amended 2026-12-02).

### The latest check, without N+1

Every monitor in the API carries `latest_check` (its newest check, or `null`).
Asked for in the serializer, that is one extra query per monitor: 7 queries to
list 5 monitors. The list now gets it from the same statement, through a
correlated subquery that stops at the first entry of the `(monitor_id,
checked_at)` index:

| Listing 10 monitors with 50,000 checks each | Queries | Time   |
| ------------------------------------------- | ------- | ------ |
| one query per monitor                       | 11      | 10 ms  |
| one statement with a subquery               | 1       | 2 ms   |
| `prefetch_related` with a sliced queryset   | 2       | 435 ms |

The third row is why counting queries is not enough: it reads every check to
keep ten. [ADR 0012](docs/adr/0012-latest-check-without-n-plus-one.md).

### Rules the database enforces

| Rule                          | Constraint                                                                               | Violation → API |
| ----------------------------- | ---------------------------------------------------------------------------------------- | --------------- |
| Monitor names are unique in an organization | `uq_monitor_name` (unique on `name` among monitors not deleted, in each organization's schema) | 409             |
| A monitor's `timeout_s` is less than its `interval_s` | `ck_monitor_timeout_below_interval` (check)                      | 400             |
| A monitor's `interval_s` is at most 86,400 | `ck_monitor_interval_at_most_day` (check), also a validator: the API answers 400 before Postgres sees it | 500, a bug      |
| A monitor's `degraded_latency_ms` is null, or from 1 to below its `timeout_s` × 1000 | `ck_monitor_degraded_below_timeout` (check) | 400 on `degraded_latency_ms`, also when `timeout_s` was the field lowered |
| A team's `degraded_latency_ms` is null, or from 1 to 29,999 | `ck_team_degraded_latency_range` (check), also the serializer's bounds: the API answers 400 before Postgres sees it | 500, a bug      |
| A monitor's or a team's `availability_target` is null, or from 90 to 99.999 | `ck_monitor_availability_target_range`, `ck_team_availability_target_range` (checks), also the serializers' bounds: the API answers 400 before Postgres sees it | 500, a bug      |
| A monitor expects classes `2xx` to `5xx` and codes 200 to 599, at most 20 codes, and at least one class or code | `ck_monitor_status_classes_valid`, `ck_monitor_status_codes_valid`, `ck_monitor_expects_a_status` (checks), also the serializer's rules: the API answers 400 before Postgres sees it | 500, a bug      |
| One organization per slug     | `uq_organization_slug` (unique)                                                          | 409             |
| An organization's schema is named after its id, and is no other's | `ck_organization_schema_name_is_id` (check: `org_` and the id, or `public`), `uq_organization_schema_name` (unique) | 500, logged at ERROR: ids and schemas disagree |
| One public id per organization | `uq_organization_public_id` (unique)                                                    | 500             |
| One account per email         | `uq_user_email` (unique), `ck_user_email_lowercase` (check)                              | 409             |
| A membership's role is `owner`, `admin` or `member`, and an organization has one owner at most | `ck_membership_role` (check), `uq_membership_one_owner` (partial unique index on `organization_id` `WHERE role = 'owner'`) | 500, a bug: invites and role changes give `admin` or `member` only, and sign-up makes the one owner |
| One current team per monitor, and a period never ends before it starts | `uq_monitor_team_open` (partial unique index on `monitor_id` `WHERE until IS NULL`), `ck_monitor_team_period` (check); only the trigger writes the table | 500, a bug |
| One open incident per monitor and kind | `uq_one_open_incident_per_kind`: partial unique index on `(monitor_id, kind)` `WHERE resolved_at IS NULL` | 409             |
| An incident's kind is `availability` or `latency` | `ck_incident_kind` (check), also the serializer's choices | 500, a bug      |
| Team names are unique in an organization, ignoring case | `uq_team_name` (unique index on `lower(name)`, in each organization's schema) | 409             |
| A team name has no whitespace around it and is not empty | `ck_team_name_trimmed` (check); the API trims the name and answers 400 for an empty one before Postgres sees it | 500, a bug      |
| One role per person per team, `lead` or `member` | `uq_team_member` (unique on `(team_id, membership_id)`), `ck_team_member_role` (check) | 409 for the first; 500, a bug, for the second: the API checks the role first |
| A monitor's team is one of its organization's, and a team with monitors is not deleted | the foreign key `monitors_team_id_ae0fe8c0_fk_teams_id`, checked at the statement (`SET CONSTRAINTS ... IMMEDIATE`) when a monitor is created or moved and when a team is deleted; Django's `PROTECT` for any other `Team.delete()` | 400 on `team_id`; 409 on deleting the team |
| Destination names are unique among an organization's live destinations | `uq_destination_org_name` (partial unique index) | 409 |
| One pending owner invitation per organization | `uq_invite_one_pending_owner` (partial unique index) | `make create-organization` and `make resend-owner-invite` refuse, naming the slug |
| One alert per incident and kind (opened, resolved, closed), one notification per event, one delivery per notification and destination | `uq_alert_incident_kind`, `uq_notification_dedup_key`, `uq_delivery_notification_destination` (unique) | none: a second worker's insert finds the first one's row and sends nothing more |
| An API key's prefix and hash are unique | `uq_api_key_prefix`, `uq_api_key_hash` (unique) | none: a new key that collides is tried with another, 3 attempts in all |

The table lists the rules a request or a task can run into. The other constraints
(formats, states, and columns that must agree with each other) are in each
model's `Meta.constraints`, and most with their tables in ARCHITECTURE.md, _Data
model_.

The code never asks "is the name free?" or "is an incident already open?" before
inserting. Two requests at the same moment could both get "yes" and both insert.
It inserts and lets Postgres decide. The `IntegrityError` is mapped to a 409, or a
400 for the timeout and threshold rules, by the constraint's name, inside `transaction.atomic()` (a
savepoint) so the failure doesn't break a surrounding transaction.

Two `psql` sessions, B starting while A's transaction is still open, measured before
incidents had a kind: the index was then `uq_one_open_incident`, on `monitor_id`
alone. Today the same race fails on `uq_one_open_incident_per_kind`, with
`Key (monitor_id, kind)=(8, availability) already exists.`

```
--- session A
BEGIN
INSERT INTO incidents (monitor_id, opened_at, cause) VALUES (8, now(), 'session A')
INSERT 0 1
SELECT pg_sleep(4)
COMMIT
A finished at 22:06:11
--- session B
B starts at 22:06:08 (A is still inside its transaction)
BEGIN
INSERT INTO incidents (monitor_id, opened_at, cause) VALUES (8, now(), 'session B')
ERROR:  duplicate key value violates unique constraint "uq_one_open_incident"
DETAIL:  Key (monitor_id)=(8) already exists.
COMMIT
ROLLBACK
B finished at 22:06:11
```

(Output from `psql -e`, trimmed: each command's echo is shown once, and the error
is moved to where it happened; psql prints errors on a separate stream. Postgres
answers B's `COMMIT` with `ROLLBACK`, because the transaction had already failed.)

B's insert waits until A commits, then fails. Through the API, 20 concurrent
`POST /monitors/5/incidents/` requests (measured before organizations; today's path
is `/t/<slug>/monitors/5/incidents/`) returned one 201 and nineteen 409s, and no 500s.

## Scheduled checks and alerts

Until D5 Pulse only checked when someone called "check now". Now it checks on its
own, with Celery:

```
beat ──every 10 s──▶ redis ──▶ scheduler: enqueue_due_checks(), in each organization's schema in turn
                                  │  claim: SELECT id FROM monitors WHERE next_check_at <= now()
                                  │         FOR UPDATE SKIP LOCKED, then next_check_at = its slot + interval_s
                                  │         (now() + interval_s once a whole slot was missed)
                                  └─▶ redis ──▶ worker: run_check(monitor_id)  (one message per claimed monitor)
                                                   │  lock:<schema>:monitor:<id> in redis, skip if another worker holds it
                                                   └─▶ services.check_monitor(): the same code as "check now"
                                                         saves the check, stamps last_checked_at,
                                                         opens / resolves incidents
```

- **beat** is the clock. It never runs tasks; it puts one message on the queue
  every 10 seconds. Run exactly one: two beats queue everything twice.
- **scheduler** runs the tick alone, on the queue `scheduler`, one at a time: a
  stopped `scheduler` and a stopped `worker` fail different signals
  ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md)). Its log has the
  `queued N checks` line of every tick.
- **worker** processes run the other tasks. Arguments cross Redis as JSON, so tasks take
  ids and load the row fresh. A monitor deleted between tick and pop is logged and
  skipped, not an error.
- `monitors/tasks.py` holds the tasks; they are thin wrappers around
  `monitors/services.py`, so the API and the scheduler share one code path.
- Beat looks every 10 s, so a monitor is checked at the first tick after its slot.
  Slots stay on a fixed grid (previous slot + `interval_s`), so a 10 s monitor is
  checked every 10 s, not "10 s after the scheduler last got to it".

### Alerts

When an incident opens or resolves, or is closed because its monitor was deleted,
each of the organization's destinations is told: a signed JSON webhook, a Slack
line or a mail ([ADR 0054](docs/adr/0054-delivery-per-destination.md)). The design
is built around one fact: **a task can run twice** (a worker stopped after sending,
before recording it, or the same event queued twice). Three layers make that
harmless:

1. **One row per event.** `alerts` has a unique constraint on `(incident_id, kind)`
   with kind `opened`, `resolved` or `closed`. Recording the event twice is a no-op at the
   database, so an incident can never produce two "opened" alerts.
2. **One delivery per destination, claimed before each attempt.** The alert's
   notification is made in the same transaction, with one delivery for each
   destination; a worker claims a delivery under a lease before it sends, so two
   workers never send it at once (_Sending to a destination_).
3. **The receiver drops repeats.** When an attempt times out, Pulse cannot tell a
   request that was lost from an answer that was lost, so it sends again:
   delivery is at least once. Every attempt of a delivery carries the same
   `webhook-id`, and a receiver that keeps the ids it has handled drops a repeat.
   The catcher does.

The alert, its notification and its deliveries are written in the transaction that
changes the incident, and the deliveries are queued once it commits
(`orgs.tenancy.on_commit`), so a worker can never pick up a message for a row that
isn't visible yet. The message names the organization's schema, and the
`deliveries` container sends from there.

**Who is told.** An opening goes to every active destination of the organization.
Its ending, `resolved` or `closed`, goes to each destination told the opening (at
least one attempt, or still being tried), even one whose URL changed since, and
never to one added after: nobody there knew it had opened. A destination deleted
or switched off since gets nothing (`skipped`).

**Retries** are per delivery: _Sending to a destination_ says which answers stop
them and how long they last. A *monitored target* being down is never a task
failure: `run_check` records the result and finishes normally, so it is never
retried and uptime numbers stay honest.

**What each receiver gets.** A webhook, the JSON body below, signed with its
destination's secret (_Sending to a destination_). Slack, one line:
`[acme] flaky is down: 3 failed checks in a row. Incident 37, since 03:18 UTC.`
A mailbox, a mail with the subject `[Pulse] acme: flaky is down`, that line and
the incident's facts; the ending answers the opening, so mail clients thread
them. Each attempt words them from the incident as it is
then: an opening retried after the incident ended says how it ended.

Webhook body, for example:

```json
{"organization_id": "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07", "organization": "acme",
 "alert_id": 52, "event": "incident.resolved", "monitor": "flaky",
 "monitor_id": 15, "incident_id": 37, "incident_kind": "availability",
 "cause": "3 failed checks in a row", "opened_at": "2026-11-10T03:18:42Z",
 "resolved_at": "2026-11-10T03:19:22Z", "downtime_seconds": 39,
 "closed_reason": "recovered", "incident_state": "resolved"}
```

`incident_kind` is `availability` or `latency` (_Slow responses_), and `cause`
is what Pulse wrote when it opened the incident. `downtime_seconds`, `null` in
an `opened` alert, is how long the incident lasted, for either kind: for a
latency incident, how long the monitor was slow. Its name stays until the
payload gets a version. `closed_reason` says how the incident ended: `null` while it was
open when the alert was made, `recovered` once it recovered. `incident_state` is
the incident as it is at this attempt (`open`, `resolved` or `closed`). Values may
be added: a receiver treats one it does not know as an ending.

**When a monitor is deleted.** Its open incidents close (_Deleting a monitor_).
An `opened` delivery with no attempt yet is `skipped` (`monitor_deleted`) and is
never sent: nobody was told. Each closed incident gets one alert with `"event":
"incident.closed"`, `"closed_reason": "monitor_deleted"`, `resolved_at` the
deletion time and `downtime_seconds` `null` (the outage did not end; monitoring
did), sent to each destination told its opening; Slack and mail say who deleted
the monitor (an email, or an API key's prefix). An ending already owed, a
`resolved` of an earlier incident still retrying, is still sent. A receiver closes
its alert on `incident.closed` as on `incident.resolved`.

`organization_id` is the organization the alert is from: its public id, which is
never given to another organization. `organization` is its slug, for people reading
the alert; the slug of a purged organization can be given to a new one once its
hold is over (_The purge_), so a receiver never tells organizations apart by it.
`alert_id`, `monitor_id` and `incident_id` are counted per organization.

**Receiving alerts: dropping repeats.** Drop a repeat by its `webhook-id`, the
delivery's id: a random UUID, the same on every attempt of one delivery and never
given to another. Keep the ids at least 7 days (`PULSE_DELIVERY_MAX_AGE_HOURS`'s
upper bound is 168). The `(organization_id, alert_id)` pair of earlier releases
still names one alert, but one alert sent to two of your destinations is two
deliveries.

### Maintenance windows

A planned deploy is not an outage. `PATCH /t/<slug>/monitors/<id>/` with
`{"maintenance_until": "<ISO datetime in the future>"}` puts a monitor in
maintenance until then; `null` ends it now. While it lasts:

- Checks still run and are saved, each marked `during_maintenance`, and uptime
  leaves them out: `maintenance_percent` sits next to every `uptime_percent` (the
  uptime endpoint, the status page), so a long window cannot quietly flatter the
  figure. With every check of the 7, 30 or 90 days in maintenance, uptime is
  `null`, not 100.
- No incident of either kind opens, and no alert is sent for one.
- An outage that began before the window is still an outage: while an
  availability incident opened before the window is open, its checks are not
  marked, so they count in uptime, and it resolves as usual once M checks pass,
  during the window too. A latency incident opened before the window resolves
  the same way, after M fast checks; it does not change which checks are marked.
- An incident opened by hand during the window, to announce the deploy, stays open
  until the window has ended and checks pass, and the window's checks stay marked.
  Open the window first, then the incident: one opened before the window counts as
  an outage. One still open after its window counts as an outage in the next.
- After the window, an incident opens after N failing checks in a row made after
  it, or a latency incident after N slow ones: those at the end of the window do
  not count. A deploy that ends broken is found N checks after its window, like
  any outage. One exception: after an outage that began before the window and
  lasted into it, the window's checks were not marked, so slow answers at its end
  count, and a latency incident can open sooner (ADR 0038, amended 2026-12-03).
- The public status page shows the monitor as `maintenance`, unless an incident
  is open (_Status page_). Members list the monitors in a window now with
  `GET /t/<slug>/monitors/?in_maintenance=true`, and the others with `false`.

A check counts as run during maintenance when its probe starts while the window
is open: `checked_at` is read from the database clock just before the probe, as
everywhere else, and the window is judged at that time. Checks saved
before this was built (release with migration `monitors.0018`) are
not marked: past windows were never recorded, and their failures still count in
uptime over those hours ([ADR 0037](docs/adr/0037-check-outcomes-and-expected-status.md)).
The window's start is kept, and every monitor answer shows it as
`maintenance_started_at`: the change that opens a window sets it, and one that
moves its end keeps it.

How far ahead ([ADR 0035](docs/adr/0035-roles-in-two-scopes.md)):

- A member of the monitor's team may set an end at most 24 hours after the
  window's start; a later one answers 403 `role_not_allowed`. Moving the end
  keeps the start, so renewing a window every day stops at 24 hours. A window
  opened at 08:00 can be moved to end at 07:00 the next day, not at 09:00.
- The team's lead, an admin or the owner may set a later end, such as three days
  for a weekend migration.
- Anyone who may change the monitor may shorten or end any window, a lead's
  included, or send the stored end back unchanged.
- Nobody sets an end more than 92 days from now: 400
  `{"maintenance_until": ["Maintenance can end at most 92 days from now."]}`,
  whoever asks. It catches a mistyped year.
- A monitor created in maintenance starts its window then: more than 24 hours
  ahead needs a lead of its team, an admin or the owner.

The limit stops mistakes, not someone set on silencing a monitor: a team member
can end a window and open another, or change the URL, the interval or the
expected status. A public monitor's window is visible to anyone: its status
page shows `maintenance` while it lasts
([ADR 0038](docs/adr/0038-slow-responses-and-status-codes.md)).

### catcher: the alert inbox

`catcher/` is a tiny FastAPI app standing in for a customer's receiver. It keeps
one inbox per webhook destination: `PUT /inboxes/<name>` with
`{"secrets": ["<the destination's whsec_ secret>"]}` registers one, and the
destination's URL is `http://catcher:8000/hooks/<name>`. A delivery signed with
another secret is answered 401, one to an unknown inbox 404, and a `webhook-id`
already stored 200 `{"stored": false, "duplicate": true}`.
`POST /inboxes/<name>/answer` with `{"status": 503}` makes the inbox answer that
after verifying, to watch retries; `{"status": 200}` puts it back. Inboxes and
the ids they have seen are kept in the `catcher-data` volume.

It is also a fake Slack: development's `PULSE_SLACK_WEBHOOK_BASE` is
`http://catcher:8000/slack/services/`, so a Slack destination's URL there is
`http://catcher:8000/slack/services/T<team>/B<channel>/<token>`. Its messages are
in the inbox `slack-<token>`, answered `ok`; `POST /inboxes/slack-<token>/answer`
with `{"status": 404}` makes it answer `no_service` (429: `rate_limited` with
`Retry-After: 30`). Mail to an email destination is in Mailpit
(http://127.0.0.1:8025).

`GET /` (http://localhost:8400/) lists everything received, newest first, and
`GET /?inbox=<name>` one inbox's. `make seed` gives `acme` and `globex` each a
webhook into the inbox `<slug>-general`, a Slack channel into
`slack-<slug>chat`, and the mailbox `oncall@<slug>.test` in Mailpit.

### Watch it work

After `make seed`, with acme's monitor of `flaky`:

```bash
docker compose logs -f deliveries                               # one terminal
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "500"}'
# ~1 min later: three failed checks, an incident opens, "delivery_sent: N" once per destination
curl -s 'localhost:8400/?inbox=acme-general' | python3 -m json.tool | head -30   # the signed alert
curl -s 'localhost:8400/?inbox=slack-acmechat' | python3 -m json.tool          # the Slack line
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "ok"}'
# ~40 s later: two passing checks, the incident resolves, a second alert with downtime_seconds
curl -X POST localhost:8400/inboxes/acme-general/answer -H 'Content-Type: application/json' -d '{"status": 503}'
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "500"}'
# the webhook's attempts are refused: "delivery_retry: N next at ..." with growing, jittered waits;
# Slack and mail are sent meanwhile
curl -X POST localhost:8400/inboxes/acme-general/answer -H 'Content-Type: application/json' -d '{"status": 200}'
# its next attempt is sent; undo the demo with {"mode": "ok"} to flaky
```

Useful when something doesn't move:

```bash
docker compose exec worker celery -A config inspect ping        # is a worker listening on the queue?
docker compose exec worker celery -A config inspect registered  # which tasks it knows (unregistered task = module not imported)
docker compose exec redis redis-cli llen celery                 # messages waiting in the default queue
```

## One check per interval

With one worker Pulse looked correct. With three it checked the same monitor
several times per interval, sometimes from two workers at once. Why, the options
and the trade-offs: [ADR 0008](docs/adr/0008-one-check-per-interval.md).

### Reproducing the duplicates

```bash
docker compose up -d --scale worker=3
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "slow", "slow_seconds": 14}'
curl -X PATCH localhost:8100/t/my-team/monitors/<id>/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"interval_s": 16, "timeout_s": 15}'
```

A check now takes 14 s and, because the scheduler looks every 10 s, some slots come
10 s after the last. (The figures below were measured with `interval_s` 10, which is
now refused with a `timeout_s` of 15, ADR 0008; with 16, today's code checks the
monitor 20 or 30 s apart.) Two queries show the damage. The first finds checks
that *finished* within 5 s of each other; the second finds checks that were *in
flight together*: a check's start is `checked_at` minus its `latency_ms`.

```sql
-- finished close together
SELECT monitor_id, checked_at, gap FROM (
  SELECT monitor_id, checked_at,
         checked_at - lag(checked_at) OVER (PARTITION BY monitor_id ORDER BY checked_at) AS gap
  FROM checks WHERE checked_at > '<start of the run>'
) t
WHERE gap < interval '5 seconds';

-- in flight together
SELECT monitor_id, started_at, checked_at AS finished_at FROM (
  SELECT monitor_id, checked_at,
         checked_at - latency_ms * interval '1 ms' AS started_at,
         lag(checked_at) OVER (PARTITION BY monitor_id ORDER BY checked_at) AS previous_finished_at
  FROM checks WHERE checked_at > '<start of the run>'
) t
WHERE started_at < previous_finished_at;
```

Both need the time filter on a seeded database: `seed_checks` scatters its fake
checks at random, seconds apart.

Before the fix, on the code from D6:

| Scenario | What happened |
| -------- | ------------- |
| 14 s checks, 10 s interval | checks in overlapping pairs: one starts at :02, the previous one finishes at :06. The first query stays empty (the pair *finishes* 10 s apart); the second finds every pair |
| workers stopped for 38 s, then started | six checks of the monitor in one second: the first query returns five rows |

```
 monitor_id |          checked_at           |       gap
------------+-------------------------------+-----------------
         15 | 2026-11-11 07:25:15.277371+00 | 00:00:00.007184
         15 | 2026-11-11 07:25:15.28039+00  | 00:00:00.003019
         15 | 2026-11-11 07:25:15.291851+00 | 00:00:00.011461
         15 | 2026-11-11 07:25:15.411178+00 | 00:00:00.119327
         15 | 2026-11-11 07:25:16.297054+00 | 00:00:00.885876
```

The cause was the same both times. A monitor was "due" while `last_checked_at +
interval_s` had passed, and `last_checked_at` only moved when a check *finished*.
A slow check, or workers that were away, left the monitor due at the next tick.

### The fix

Two mechanisms, each for one problem:

- **Claim in Postgres** so an interval is queued once. `enqueue_due_checks`
  selects due monitors `FOR UPDATE SKIP LOCKED` and moves `next_check_at` to the
  next slot in the same transaction.
- **Lock in Redis** so a monitor is checked by one worker at a time. `run_check`
  starts with `SET lock:<schema>:monitor:<id> <token> NX EX 90` (`lock:org_17:monitor:5`)
  and skips if the key exists. Ids repeat across organizations, so the key names
  the schema.

|                           | Redis lock                                               | Postgres claim                                    |
| ------------------------- | -------------------------------------------------------- | ------------------------------------------------- |
| Simpler?                  | two functions and a Lua script, plus a TTL to get right  | one query and one column: the simpler of the two  |
| Survives Redis being down? | no: without the lock store no check runs                 | yes, it only needs Postgres. In this stack Redis is also the queue, so nothing is queued either way |
| 14 s check, 10 s interval | one check every 30 s                                     | one every 10 s, overlapping                       |
| If only one               |                                                          | this one: it removes the cause and assumes nothing about how long a check takes |

Both are kept because they stop different things. The claim cannot prevent a
check that outlasts its interval from overlapping the next; the lock cannot
prevent the duplicate message from being queued in the first place. Together, the
slow monitor above was checked every 20 s at `interval_s` 10, one check at a time;
at 16 it is checked 20 or 30 s apart.

```bash
docker compose exec redis redis-cli -n 1 keys 'lock:*'       # held locks
docker compose exec redis redis-cli -n 1 ttl lock:org_17:monitor:<id>   # my-team's schema, found as in _Database_
```

### When the lock lies

A first version of the lock had a 30 s TTL and released with a plain `DEL`. With
the TTL set to 5 s and checks taking 14 s:

1. Worker A takes the lock and starts checking.
2. After 5 s the key expires. A is still checking.
3. Worker B takes the lock and starts too. Two workers now "hold" it.
4. A finishes and deletes the key. It is B's key. A third worker could now start.

The checks overlapped exactly as they had without a lock. Two things were wrong,
and each has its own fix:

- **The lock expired under a running check.** `timeout_s` is at most 30 s, but a
  connect and a first read that each take almost that long add up to twice it.
  Rather than trust an estimate, Celery kills a `run_check` at 75 s and the lock
  lives 90 s. A check can no longer outlive its lock.
- **A deleted a lock that was no longer its own.** The key's value is now a random
  token, and release is a Lua script that deletes the key only if it still holds
  that token. A script runs as one step in Redis; "read, compare, delete" as
  separate commands would leave a gap for the key to expire and be retaken.

`tests/monitors/test_locks.py` replays the four steps against a real Redis.

The long TTL has a price: a worker that dies mid-check leaves its lock behind,
and that monitor is not checked until the lock expires. An orderly stop avoids
it, because the worker's `stop_grace_period` (80 s) lets running checks finish.

### After the fix

Three workers, the same slow monitor, ten minutes: both queries return no rows.
31 checks, each 20 s after the last; 35 queued checks were skipped because the
monitor was still being checked. Stopping the workers for 38 s and starting them
again: no rows either, and one check where there had been six.

## Status page

`GET /t/<slug>/status` is public: no login. For each of the organization's monitors
with `is_public` set, whatever its team or contact, it returns `state`,
`stale`, `not_checked_since`, `uptime_percent` (checks run during maintenance left out), `maintenance_percent`,
`p95_latency_ms`, `coverage_percent` and `hours_without_checks` over the last 90 days, and its three latest incidents opened
since it was last made public: an incident opened while it was private, whose
cause a team member may have typed, is never listed, and still sets its `state`
while it is open. It never returns a monitor's URL, team or contact, and a private monitor is
not on it at all.

| `state`       | While                                                                                     |
| ------------- | ----------------------------------------------------------------------------------------- |
| `down`        | an `availability` incident is open                                                        |
| `degraded`    | else, a `latency` incident is open: answering, but slowly; its cause names the threshold  |
| `maintenance` | else, a maintenance window is open (`maintenance_until` is ahead)                         |
| `unknown`     | else, Pulse has no result newer than the monitor's freshness limit, or none at all          |
| `up`          | otherwise                                                                                 |

An open incident wins over maintenance: an outage that began before the window
is still shown as one ([ADR 0038](docs/adr/0038-slow-responses-and-status-codes.md)).
Both win over `unknown`. More values may come: a page that reads `state` should
show a value it does not know as unknown.

**Freshness.** A result stays fresh for the larger of 3 × `interval_s` and 180 s,
counted from the last result's start: a monitor checked every 10 s or 60 s turns
`unknown` 180 s after its last result, one checked every 3,600 s after 3 hours.
So when `worker` or `beat` stops, or Redis is down and scheduled checks cannot
run, every monitor turns `unknown` within a few minutes instead of staying `up`.
`unknown` is not an incident: nothing opens, resolves or alerts. An incident
that is open when the checks stop stays open, with `stale` true and
`not_checked_since` the time of the last result; `not_checked_since` is also set
on an `unknown` monitor, and null otherwise. The monitor API shows the same
`state` and `stale` for each monitor (`GET /t/<slug>/monitors/`). The rule is one
function, `monitors.state.state_of`
([ADR 0047](docs/adr/0047-truthful-status.md)).

**Results that finish late.** A check is dated when its probe starts, on the
database clock, and `last_checked_at` never moves back. A scheduled check that
times out after 30 s is older than a check now that started 5 s after it, so it
neither replaces the newer result as `latest_check` nor counts after it in the
incident rules.

**Changing `interval_s`.** The next check is due one new interval after the last
result, or at its current time if that is sooner (now if it was never checked), and
never before the change unless it was already due. Shortening 3,600 s to 60 s on a
monitor last checked 30 minutes ago makes it `unknown` at once and due at once (its
`next_check_at` reads the time of the change): the next 10 s tick checks it. Lengthening 60 s
to 3,600 s keeps its next slot; the freshness limit always uses the current
interval, so a monitor `unknown` under the old interval can be `up` again under
the new one without a new check.

**Coverage.** Uptime counts the checks Pulse made: hours with no check are not
counted as up, they are counted apart. `coverage_percent` is the share of the
window's whole UTC hours during which the monitor had a fresh result (an hour is
covered when it, or an hour before it within the freshness limit, holds a check),
and `hours_without_checks` the hours that had none. A monitor checked every minute
for 4 hours and then not at all for 20 reads 100% up, 16.67% covered and 20 hours
without checks over that day. One checked every 2 hours, or once a day, as
configured, is fully covered. Hours whose checks all ran during maintenance are
left out of both; hours before the monitor was created are not counted, and its
creation hour and the current hour count only once covered. The uptime endpoint,
the breakdown (each day too) and this page carry both fields
([ADR 0047](docs/adr/0047-truthful-status.md)).

```bash
curl -s localhost:8100/t/my-team/status | python -m json.tool
```

The page takes at most eight queries whatever the number of monitors, and they
add up 90 days of checks. So it is cached in Redis under `status:page:<release>`
(`<release>` is `info.version` of `docs/openapi.yaml`, shown on `/docs`; releases
up to 0.2.0 used `status:page`), one per organization (the key starts with
its schema), for
`PULSE_STATUS_CACHE_SECONDS` (default 15): a request returns the cached page if
there is one, otherwise builds it, stores it and returns it. When an incident
opens or resolves the key is deleted, with the previous release's while both
serve during a roll, so the next visitor sees the change at
once instead of up to 15 s later; so does a change to a public monitor, a
maintenance window opened or ended included. A window that ends by itself, at
its `maintenance_until`, drops nothing: the page can show `maintenance` up to
15 s after it. Options and trade-offs:
[ADR 0009](docs/adr/0009-status-page-cache.md).

```bash
docker compose exec redis redis-cli -n 1 ttl org_17::1:status:page:0.3.0   # the schema (my-team's is org_17 here), then Django's ":1:", then the release (0.3.0 here)
```

### The live page

http://localhost:8100/t/my-team/status/live is the same page for a browser. It asks
`/t/my-team/status` every 5 seconds and redraws when something changed, so an incident
shows up, and clears, with nobody refreshing. It draws `up` green, `degraded`
amber, `maintenance` blue, `down` red and `unknown` grey, and its first line counts
the monitors that are not up, the worst first ("Of 4: 1 down, 1 degraded, 1 not
checked recently"); a state it does not know is counted under its own name,
uncoloured. An `unknown` monitor says "not checked recently, last check <time>"
(or "not checked yet"), and a `stale` one "not checked since <time>". Under
90 days of coverage it adds "observed <n>% of the period, <h> hours without
checks" to the monitor's numbers.

Most of those requests cost almost nothing. `/t/<slug>/status` sends an `ETag`, the page
sends it back as `If-None-Match`, and while nothing has changed the answer is
`304 Not Modified` with no body:

```bash
ETAG=$(curl -sI localhost:8100/t/my-team/status | tr -d '\r' | awk -F': ' 'tolower($1) == "etag" {print $2}')
curl -s -o /dev/null -w '%{http_code}\n' -H "If-None-Match: $ETAG" localhost:8100/t/my-team/status
```

The first line asks for the headers only (`-I`), picks the `ETag` line out of
them and keeps its value in `$ETAG`. The second sends that value back in
`If-None-Match`, throws the body away (`-o /dev/null`) and prints only the
status code: `304`. Without the header the same request prints `200`.

Polling and not Server-Sent Events, because with sync gunicorn workers every open
tab would hold a worker: [ADR 0025](docs/adr/0025-live-status-page.md).

### On your own site: CORS

The status API has three kinds of client: the live page above, served by Pulse
itself; programs such as curl or another server; and a page on another site, say
a customer's `https://status.example.com`, whose script calls
`/t/my-team/status`. A browser hands the answer to that script only if Pulse
allows it in `Access-Control-Allow-Origin`: that is CORS. The data is public, so
every website may read it:

```js
const answer = await fetch("https://pulse.example.com/t/my-team/status");
const page = await answer.json();  // the same JSON as with curl
```

Every answer of `/t/<slug>/status`, 304s included, carries
`Access-Control-Allow-Origin: *` and `Access-Control-Expose-Headers: ETag`. The
browser's own cache already sends `If-None-Match` for a plain `fetch` like this
one, and hands the script the kept body when Pulse answers 304. A script that
sends `If-None-Match` itself, as the live page does, can read the `ETag` to do so;
that header makes the browser ask first with `OPTIONS` (a preflight). The answer
is a 204 that allows `GET`, `HEAD` and `OPTIONS` and the `If-None-Match` header,
and the browser keeps it for 10 minutes. The headers are
the same whoever asks, and cost no query. No cookies or tokens are ever allowed
(`Access-Control-Allow-Credentials` is never sent), and no other endpoint sends
CORS headers. To see them:

```bash
curl -s -o /dev/null -D - -H 'Origin: https://status.example.com' localhost:8100/t/my-team/status
```

`-s` hides the progress meter, `-D -` prints the answer's headers, `-o /dev/null`
drops the body, and `-H` sends
the `Origin` a browser would. The headers include `Access-Control-Allow-Origin: *`
with that `Origin`, with another, or with none. Why every website and not a list
per organization: [ADR 0027](docs/adr/0027-cors-for-the-status-api.md).

### Benchmark

Measured in D9, before organizations, when the page was `/status`.
10 monitors, 500,000 seeded checks, 60 incidents. gunicorn with 2 workers,
`DJANGO_DEBUG=false`. 2000 requests from 50 concurrent keep-alive clients, the
shape of `hey -n 2000 -c 50 http://localhost:8100/status`, sent by a small httpx
script. "Without cache" is `PULSE_STATUS_CACHE_SECONDS=0`; "with cache" starts
from an empty cache, so it includes the first misses.

|                         | p50      | p95       | p99       | throughput |
| ----------------------- | -------- | --------- | --------- | ---------- |
| without cache           | 9,192 ms | 10,505 ms | 11,828 ms | 6 req/s    |
| with cache (15 s)       | 50 ms    | 92 ms     | 579 ms    | 718 req/s  |

One client at a time, no queueing: 425 ms (p50) and 504 ms (p95) without the
cache, 2.7 ms and 4.2 ms with it.

Without the cache every request runs the 0.4 s aggregate and two workers serve
50 clients, so most of the nine seconds is waiting in line. With it, almost every
request is one Redis read. The cached p99 is the stampede: the first 50 requests
all missed and all built the page.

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
table grows with time. Each of the two deletions is one `DELETE`: no row passes
through the worker, and a week of checks of 500 monitors goes in under a second.

Each complete day is then summed up once more, into one row of `check_days`
per monitor and team: the same counts and jsonb counts as the hours, the
`invalid_checks` that were no result, and the day's clock hours the monitor was
alive in, judged as the uptime endpoint judges them (`hours_counted`,
`hours_maintenance`, `hours_covered`: an hour with no check is counted and not
covered, never left out). A monitor moved during a day has one row per team, each
hour going to the team it was in when the hour began (`monitor_team_periods`).
Days and months are UTC for every organization (the owner's decision,
2026-12-15): a team in UTC-8 sees a month that starts at 16:00 local time. A day
is stored once its last hour has settled, about ten past midnight UTC, and is
never changed again: deleting the monitor's checks and hours later, or the
monitor, leaves it as it was. These rows hold ids, counts, status codes and cause
names, nothing else, and are kept `PULSE_DAILY_ROLLUP_DAYS` days (default 400:
the current month and the 12 before it); so are the team periods that ended within
them, and a monitor's current period whatever its age. The reliability report
reads them ([ADR 0055](docs/adr/0055-reliability-reporting.md)). A purged monitor
leaves its ids and times (`purged_monitors`) and the kind, times and ending of
each incident (`incident_summaries`), never its name, URL or an incident's cause;
they go at the same horizon ([ADR 0059](docs/adr/0059-purge.md)).

The first run after the upgrade starts `PULSE_DAILY_ROLLUP_DAYS` days back, at the
first day a monitor existed if later, and stores 31 days per run, so 400 days take
13 hourly runs. Days whose hourly rows were already gone are stored as days without
checks. 31 days of 500 monitors took 5 s on a development laptop.

Beat queues the job at ten past every hour (`monitors.tasks.roll_up_checks`), and
a worker runs it. To see what it did, search the worker's log for its one line
per run:

```bash
docker compose logs worker | grep "rolled up"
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
- `p95_latency_ms` over 7 days is exact. Over 30 and 90 days it is read from the
  buckets and is within 5% of the real one. The hours store buckets and not
  their own p95 because percentiles of separate hours cannot be combined: the
  average of hourly p95 was tried first and said 460 ms where the rows said 193.
- A 30- or 90-day window starts at the top of an hour.
- The breakdown reads the same windows: its counts are exact for every window,
  and its p95s are like uptime's.

`PULSE_RAW_CHECK_DAYS` (default 7) is how long raw checks are kept; a window up
to that long is always computed from them. It must be at least both thresholds,
which count raw checks (_Choosing N and M_). Options, measurements and what it
costs: [ADR 0024](docs/adr/0024-check-retention.md).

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

A password-reset link that was never used is deleted a day after it expired (a
used one is deleted when used), at 03:25 UTC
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

### The purge

A deleted monitor is kept until its `purge_after` (_Deleting a monitor_); then
the purge removes it for good: its checks, hourly rows, incidents and alerts. Its
daily figures stay, with its id, team and times (`purged_monitors`) and the kind,
times and ending of each incident (`incident_summaries`), so the reliability
report for any period it lived in gives the same figures, with `name` null.

Its delivery history stays too, stripped: each notification about it, its
deliveries and their attempts remain in the delivery log (_The delivery log_)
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
keeps and why: [ADR 0059](docs/adr/0059-purge.md).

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
`make hold-slug` keeps one for ever (_Deleting and restoring an organization_).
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
backup: [docs/RESTORE.md](docs/RESTORE.md)):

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
`PULSE_PURGE_ENABLED=false` (_Configuration_) switches it off without a release:
it then logs `purge off: monitor 12 in acme (<public id>) left as it is` for each,
and `purge off: slug of organization <public id> not released`, removes and
releases nothing, and every start warns (`pulse.W004`) until it is on again. Purged
rows stay in the dumps until `PULSE_BACKUP_KEEP_DAYS` and the off-site retention
remove them. A whole restore brings back what its dump held: what was purged since
comes back deleted, and the next run (or `make purge`, step A11 of
[docs/RESTORE.md](docs/RESTORE.md)) removes it again; what was deleted after the
dump was made comes back as it was then, not deleted. Restoring one purged
organization (`make restore-tenant`) is refused, naming its public id.

### Invites

Invites are not deleted: a used, revoked or expired one stays in `invites`, with
the invitee's email, until its organization is purged. Who invited whom is in the
audit log (_What is recorded_); deleting old invites is later
([ADR 0040](docs/adr/0040-invites-without-email.md), _When to revisit_).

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
([ADR 0044](docs/adr/0044-audit-log.md)).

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
| `organization.deleted`, `organization.restored` | the owner deleted the organization, or restored it before its `purge_after` |
| `organization.created` | a signup, or the operator creating it (by `system`), in the new organization's log |

Each entry says who acted (a person's email and account id, `key:<prefix>` for an
API key, or `system`) with their organization role and their role in the target's
team then; the action; the target (`monitor`, `team`, `member`, `invite`,
`api_key`, `destination`, `delivery`, `organization`) and its id as the API shows it; the person the change is
about; the fields that changed, each with its before and after; the request id; and
the time on the database's clock. Logins, sessions and other account events are in
`GET /me/activity`, not here. Passwords, tokens, keys and recovery proofs are never
recorded ([SECURITY.md](SECURITY.md), _In the audit log_).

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
(`mfa.reset`), an organization deleted or restored by its owner
(`organization.deleted`, `organization.restored`), a slug held for ever (`slug.held`, with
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
(`make seed` writes its people and team directly; its monitors are recorded). [ARCHITECTURE.md](ARCHITECTURE.md), _Known limits_, lists them all.

## Logs

Every process (`api`, `worker`, `deliveries`, `scheduler`, `beat`) writes one JSON
object per line to stdout,
where Docker collects it ([ADR 0017](docs/adr/0017-json-logs-and-request-ids.md)).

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
| `method`, `path`, `status`, `duration_ms`   | `request finished`, one per request                       |
| `exc_info`                                  | a line that logs an exception: the traceback, as one string |
| `api_key_id`, `api_key_prefix`              | every line written while a request made with an API key is served: the key's id and its 8 shown characters. `api_key_created` and `api_key_revoked` carry `api_key_id` too, for the key they changed |

`PULSE_LOG_LEVEL` sets the level for all five.

### Following one request

Each request gets an id: the caller's `X-Request-ID` if it sent one of 1 to 64
characters from `[A-Za-z0-9._-]`, otherwise a new uuid4. It comes back in the
response's `X-Request-ID` header and is on every line the request causes,
including in the containers that run the tasks it queues. Here the third failed
"check now" opens an incident, and the alert it queues is delivered by
`deliveries` under the same id:

```bash
curl -X POST localhost:8100/t/my-team/monitors/8/check/ -H "Authorization: Bearer $TOKEN" \
  -H 'X-Request-ID: demo-check-3'
docker compose logs --no-log-prefix api worker deliveries | jq -R -c 'fromjson? | select(.request_id == "demo-check-3")'
```

```json
{"level": "INFO", "logger": "core.middleware", "message": "request finished", "method": "POST", "path": "/t/my-team/monitors/8/check/", "status": 200, "duration_ms": 86, "request_id": "demo-check-3", "organization_id": "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07", "organization": "my-team", "time": "2026-11-13T08:02:47.486868+00:00"}
{"level": "INFO", "logger": "notifications.deliveries", "message": "delivery_sent: 3", "request_id": "demo-check-3", "organization_id": "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07", "organization": "my-team", "task_id": "7dbfae3c-c642-4c6e-a636-5b15427f683f", "task": "notifications.tasks.send_delivery", "time": "2026-11-13T08:02:47.497594+00:00"}
```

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

## Health and readiness

|           | `GET /health`                    | `GET /ready`                                         | `GET /ready/pipeline`                                  |
| --------- | -------------------------------- | ---------------------------------------------------- | ------------------------------------------------------ |
| Asks      | nothing                          | `SELECT 1` on Postgres, `PING` on Redis              | every organization's monitors, both Redis URLs         |
| 200 means | the process answers              | and it can do its job                                | and Pulse is doing its work: checks claimed and run    |
| Otherwise | no answer at all                 | 503, with the failed dependency named                | 503 `degraded`; which part, only with the metrics token |
| For       | whatever restarts a dead process | whatever decides to send traffic                     | whatever tells someone                                 |

```bash
$ curl -s localhost:8100/ready
{"status":"ok","checks":{"database":"ok","redis":"ok"}}
$ docker compose stop postgres
$ curl -s -w ' [%{http_code}]' localhost:8100/ready
{"status":"unavailable","checks":{"database":"failed","redis":"ok"}} [503]
$ curl -s -o /dev/null -w '%{http_code}' localhost:8100/health
200
```

`/health` must not check the database. If it did, a database blip would make a
healthy process look dead, and whatever restarts dead processes would restart it,
which fixes nothing and adds an outage ([ADR 0018](docs/adr/0018-health-and-readiness.md)).

A dependency that hangs must not hang `/ready`. Each check gives up after
`PULSE_DEPENDENCY_TIMEOUT_S` (2 s). Measured: 0.01 s with both up, 2 s for a
paused container, 4 s for a stopped one (the name lookup is slow to fail), 8 s
with both stopped. The reason for a failure is in the log, with its traceback and
the request id, and not in the response: `/ready` is public.

### Is Pulse doing its work: `/ready/pipeline`

`/ready` stays 200 with `scheduler` or `worker` stopped: the API can still serve, and
a load balancer must not drop it for that. `/ready/pipeline` answers whether Pulse is
monitoring ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md)). Poll it from
outside Pulse and alert on 503.

| Signal | Fails when | Usually means |
| --- | --- | --- |
| `scheduler` | a monitor has been due for more than 60 s, in any organization | `scheduler` or `beat` stopped: nothing claims due monitors |
| `checking` | checks were queued more than 120 s ago and none has ended since | `worker` stopped or stuck: checks are queued and not run |
| `redis` | the broker's or the cache's Redis (`CELERY_BROKER_URL`, `PULSE_REDIS_URL`) does not answer a `PING` within `PULSE_DEPENDENCY_TIMEOUT_S` | Redis is down or unreachable |
| `delivering` | a delivery has been due for 5 minutes in an organization where no attempt started in those 5 minutes (a webhook's only while no attempt holds it); or, in 15 minutes, 5 attempts of one type failed for a cause no organization produces and none of that type was sent: the email relay unreachable or refusing before it has the recipient (its greeting, Pulse's login or sender), Slack unreachable, webhook receivers unreachable in 3 organizations | `deliveries` stopped or stuck; or the relay, Slack or the network is down. A receiver's own refusal (a 500, a revoked Slack token, an address the relay refuses) never counts |

The thresholds are constants: each follows from the 10 s tick or a check's 75 s time
limit. `checking` reads the worker's own record (two Redis keys, below), never the
monitors: a check that ends with a result, an error or killed at its time limit is
progress, so no organization's targets or settings can fail it. How many monitors are
past their freshness limit is in the logged reason. With no monitor, both are `ok`.
The record, in the cache's Redis (`PULSE_REDIS_URL`), each key kept a day:
`pipeline:checks:waiting` (when checks were queued with none ended since) and
`pipeline:checks:finished` (when one last ended).

```bash
$ curl -s -w ' [%{http_code}]\n' localhost:8100/ready/pipeline
{"status":"ok"} [200]
$ grep '^PULSE_METRICS_TOKEN=' .env | sed 's/^PULSE_METRICS_TOKEN=/Authorization: Bearer /' | curl -s -H @- localhost:8100/ready/pipeline
{"status":"ok","signals":{"scheduler":"ok","checking":"ok","redis":"ok","delivering":"ok"}}
```

- **Without the token** the body is only `{"status": "ok"}` or
  `{"status": "degraded"}`. A wrong or malformed token gets exactly that too, never a
  401: a poller must not read "unauthorized" as "down".
- **With `Authorization: Bearer <PULSE_METRICS_TOKEN>`** the body adds `signals`,
  each `ok` or `failed`. Blank (the default), nobody sees them. The reason of a
  failure is only in the API's log.
- Every answer is `Cache-Control: no-store`. It is public and never rate limited, like
  `/ready`.
- Each API process computes the signals at most every 10 s and answers from them in
  between, whoever asks. A computation gives each signal `PULSE_DEPENDENCY_TIMEOUT_S`
  (2 s): a signal that cannot finish, or fails to compute, is `failed`, never a 500.
  Measured: under 0.1 s on 5 organizations of 20 monitors; about 8 s with Redis
  stopped, as the name of a stopped container is slow to fail. A poller's timeout of
  15 s covers it.

Measured on a development stack (5 organizations, 100 monitors checked every 60 s,
polled every 10 s):

| Stopped | Failed | `/ready/pipeline` | `/ready` |
| --- | --- | --- | --- |
| `scheduler`, 2.7 minutes | 110 s after the stop (the drill's monitors fall due once a minute, together) | 503, `scheduler` failed; `checking` and `redis` `ok` throughout | 200 |
| `worker`, 3.4 minutes | 141 s after the stop: its last queued checks waited 147 s | 503, `checking` failed; the others `ok` | 200 |
| `redis`, 54 s | at the first poll, 8 s after the stop | 503, `redis` failed, and `checking` with it: it reads Redis | 503 |
| `deliveries`, 7.5 minutes, 6 alerts pending in 3 organizations | 5 min 3 s after the alerts were queued | 503, `delivering` failed; the others `ok` | 200 |
| the webhook receiver (`catcher`), 70 s, 6 alerts in 3 organizations, nothing else sent for 15 minutes | 11 s after the alerts were queued, at their first attempts | 503, `delivering` failed | 200 |

Each came back `ok` at the first poll after the restart. A change of a signal is a
WARNING in the API's log, with its reason (_DEBUGGING.md_).

Each Pulse container has a Docker health check, shown in `docker compose ps` and
waited for by `up --wait` and `depends_on`
([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md)):

| Service | Probe | Unhealthy means |
| --- | --- | --- |
| `api` | `GET http://localhost:8000/health` every 30 s | gunicorn does not answer. It stays healthy while Postgres is down (measured: 2 minutes, `/ready` 503 meanwhile) |
| `worker` | `celery inspect ping` to its own node, through Redis, every 60 s | this worker does not answer within 10 s, or Redis is down |
| `deliveries` | the same as `worker`, to its own node | the same |
| `scheduler` | the same as `worker`, to its own node | the same. Healthy does not mean ticks arrive: beat may be stopped |
| `beat` | the newest of `/tmp/celerybeat-schedule*` is under 300 s old, every 60 s | beat's loop stopped. Celery writes the schedule at least every 180 s whether or not its sends reach Redis, so a healthy beat does not mean checks are queued. The schedule is SQLite in WAL mode: the writes land in `celerybeat-schedule-wal`, and the main file can stay old |
| `redis` | `redis-cli ping` | Redis does not answer |
| `postgres` | `pg_isready` | Postgres does not accept connections |
| `backup` | `backup.py health` | the last dump failed, or the schedule stopped (_Backups_); with an off-site copy set, also from a failed copy until one succeeds, or when none was checked for an interval and two hours (_The off-site copy_) |
| `proxy` (release hosts with the `proxy` profile) | Caddy's admin endpoint, `http://127.0.0.1:2019/config/`, every 30 s | Caddy does not answer (_The shipped proxy_) |

**A health check restarts nothing.** Docker restarts a container whose process
exits (`restart: unless-stopped`), never one that is only unhealthy: an api that
hangs without exiting stays up, shown `unhealthy`. Each probe of `api` is one
request line in its log, 2,880 a day.

### Database connections

No process keeps a connection open between requests or tasks (`CONN_MAX_AGE` is
unset): each opens one when it needs Postgres and closes it after. So the most Pulse
holds at once is one per process that can work at the same time. The counts below
are a release host's (`compose.release.yaml`): in development `api` runs
`runserver`, one thread per request, and `worker` has no `--concurrency`, so Celery
starts one process per CPU.

| Service | At most | From |
| --- | --- | --- |
| `api` | 2 | `WEB_CONCURRENCY` gunicorn processes, one request each |
| `worker` | 4 | `PULSE_WORKER_CONCURRENCY` processes, one task each |
| `deliveries` | 4 | its 4 processes (`--concurrency 4`), one delivery each |
| `scheduler` | 1 | its one process, during a tick |
| `beat` | 0 | it only sends to Redis |
| `backup` | 1 | during a dump or a restore |
| `make` targets and `manage.py` commands | 1 each | while they run |

12 with the defaults, against Postgres' `max_connections` of 100. Raising
`WEB_CONCURRENCY` or `PULSE_WORKER_CONCURRENCY` raises the sum by the same number;
each `--scale deliveries=N` replica adds 4.
Measured on a development stack (before `deliveries`) with every service idle between ticks: no
connection held by Pulse in `pg_stat_activity`.

### Pulse watches itself

A monitor in acksession's own organization can check Pulse's `/ready/pipeline`, so a
stopped part of Pulse opens an incident like any other target. Every alert of an
organization goes to each of its destinations (_Alert destinations_), so give that
organization a destination on another channel than the one most likely to fail: a
Slack channel beside the email, say. It is a setup, not code (ADR 0058).

- **The monitor.** `http://api:8000/ready/pipeline`, `interval_s` 60 and `timeout_s` 15:
  with Postgres down the endpoint takes about 8 s to answer 503.

  ```bash
  curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' \
    -d '{"name": "pulse-pipeline", "url": "http://api:8000/ready/pipeline", "team_id": null, "interval_s": 60, "timeout_s": 15}'
  ```

- **Not behind HTTPS yet.** With `PULSE_HTTPS=true` (every host behind a TLS proxy),
  `http://api:8000/ready/pipeline` answers `301` to `https://api:8000/ready/pipeline`
  before the endpoint runs: only `/health` and `/ready` are exempt from the
  redirect (`SECURE_REDIRECT_EXEMPT` in `config/settings.py`), and checks never
  follow redirects, so this monitor is `down` at every check, whatever the
  pipeline does. Until `/ready/pipeline` is exempt too (not built), the self-watch
  works only where `PULSE_HTTPS` is `false`, such as development; behind a proxy,
  only the independent monitor below, which polls `https://<pulse>/ready/pipeline`
  through the proxy, watches the pipeline.
- **Pulse may check `api`.** In development `api` is in `PULSE_ALLOWED_PRIVATE_HOSTS`
  and `DJANGO_ALLOWED_HOSTS` (`.env.example`). The production template leaves both
  without it, because that allow-list is shared by every organization: adding `api`
  there lets any organization check Pulse's own API (ADR 0015). A grant for one
  organization only is not built yet.
- **What it catches and misses** is in the table below: it needs the tick, the worker
  and `deliveries` running to check and to alert, so it reports a relay or a channel
  down and the API gone, not a stopped part of the pipeline itself.

**The mail relay down** (`docker compose stop mailpit`, 10 min 26 s, 6 alert emails
queued in two organizations; the self-watch's organization has a Slack destination
and a mailbox):

| Time     | What happened                                                       |
| -------- | ------------------------------------------------------------------- |
| 04:09:22 | the relay stopped; the 6 emails queued                              |
| 04:09:45 | `delivering` failed: `email: 6 attempts failed at the relay in 2 organization(s) in 15 minutes, none sent` |
| 04:10:11 | the self-watch's first 503                                          |
| 04:12:11 | its third: incident opened, 2 min 49 s after the relay stopped      |
| 04:12:13 | Slack received `pulse-pipeline is down: 3 failed checks in a row`; the incident's email failed `relay_unavailable` |
| 04:19:48 | the relay started                                                   |
| 04:20:19 | `delivering` ok                                                     |
| 04:21:53 | the incident's opening email sent, at its next retry                |
| 04:22:11 | second good check: incident resolved; Slack `is up again after 10 min`, and its email |

Two drills from phase 1, with a monitor on `/ready`, when the tick ran in `worker` and
alerts went to one webhook; a monitor on `/ready/pipeline` fails the same way. They ran
with `interval_s` 10, which a `timeout_s` of 10 or more now refuses. An incident opens
at the third failed check in a row, so with the recipe's `interval_s` 60 keep the API
stopped for at least 3 minutes (3 × `interval_s`) to see one.

**Stopping the API** (`docker compose stop api`, 57 s) is noticed:

| Time     | What Pulse recorded                                                |
| -------- | ------------------------------------------------------------------ |
| 08:00:40 | `api` stopped                                                      |
| 08:00:54 | first failed check, `dns`; four more follow, 10 s apart            |
| 08:01:14 | third failure: incident opened                                     |
| 08:01:15 | `incident.opened` in the catcher                                   |
| 08:01:37 | `api` started                                                      |
| 08:01:50 | second good check: incident resolved, `incident.resolved` with `downtime_seconds: 36` |

**Stopping Postgres** (`docker compose stop postgres`, 70 s) is not:

| What                                     | Result                                                        |
| ---------------------------------------- | ------------------------------------------------------------- |
| `/ready`, asked from outside             | 503, `"database": "failed"`, the whole time                   |
| `/health`                                | 200                                                           |
| beat's tick in the worker                | failed six times: `OperationalError: failed to resolve host 'postgres'` |
| Checks recorded for `pulse-ready`        | none between 07:59:00 and 08:00:10                            |
| Failed checks, incidents, alerts         | 0, 0, 0                                                       |
| After `docker compose start postgres`    | `/ready` 200, checks resume, nothing says there was an outage |

With Postgres down there is nothing to queue and nowhere to write a check, an incident
or an alert. Pulse can report that its API is gone; it cannot report that its own
database is, because that is the one thing it needs to report anything. `/ready` and
`/ready/pipeline` both answer 503 (measured: in 3.8 s and 7.7 s, `scheduler` and
`delivering` failed), but something outside Pulse has to be the one asking.

### What Pulse can and cannot detect about itself

What notices each failure, and who is told. "The self-watch" is the monitor above;
"nobody" means nobody unless something outside Pulse polls it (below).

| Failure | `/ready` | `/ready/pipeline` | The self-watch | Who is told |
| --- | --- | --- | --- | --- |
| API down | no answer | no answer | yes: no answer from `api` | the self-watch's destinations |
| `beat` or `scheduler` stopped | 200 | `scheduler`, after 1 to 2 minutes (measured 110 s) | no: nothing claims its checks either | nobody |
| `worker` stopped | 200 | `checking`, after 2 to 3 minutes (measured 141 s) | no: nothing runs its checks | nobody |
| `deliveries` stopped | 200 | `delivering`, once due work is 5 minutes overdue (measured 5 min 3 s) | its incident opens, its alert waits in Postgres | nobody until `deliveries` is back; then the alert is sent |
| Mail relay down | 200 | `delivering`, once 5 attempts failed at the relay in 15 minutes and none was sent (measured 23 s from the queued emails) | yes, on another channel | the self-watch's other destinations. Mail outside alerts (invites, password resets) is not counted |
| One channel failing | 200 | for everyone (Slack unreachable): `delivering`. One organization's receiver: never, by design | for everyone: yes, on another channel | one organization's: that organization, in its delivery log |
| Redis down | 503 | `redis` (and `checking`, which reads Redis) | no: no queue, no checks | nobody |
| Postgres down | 503 | 503 | no: nothing recorded | nobody |
| Disk full | 200 while reads work | `scheduler`, once the tick cannot write its claims (expected, not tried) | no: no check can be recorded | nobody |
| Host down | no answer | no answer | no | nobody |
| Network down | no answer from outside | from outside, no answer; inside, `delivering` once the relay, Slack or receivers are unreachable | no: its alert cannot leave | nobody |
| Hosting account lost | no answer | no answer | no | nobody |

`/metrics` adds its column when it is built (ticket 39).

**During a complete Pulse outage** (its host, network, database or hosting account
gone), no monitor is checked and no notification is sent. Missed checks are not made
up afterwards: the history has a gap, and a service that failed and recovered inside
it is never recorded. Alert work Pulse had already recorded waits in Postgres and is
sent when `deliveries` runs again, up to `PULSE_DELIVERY_MAX_AGE_HOURS` (48) after its
event; older work is `expired` and stays in the delivery log (`?status=expired`),
from where an owner or admin sends it again (`POST /t/<slug>/deliveries/<id>/retry/`,
_The delivery log_).

**An independent monitor** closes that gap: a service on another network and another
provider than Pulse's host polls `https://<pulse>/ready/pipeline` every minute and
pages a named person when it answers anything but 200, or nothing, a few times in a
row. The status code alone is enough; with `Authorization: Bearer
<PULSE_METRICS_TOKEN>` it also names the failed signal, and the token is then a secret
that service holds. This is recommended once Pulse is the only monitor of
business-critical services: until then, Pulse's own outage silences every alert and
those services can fail unseen. Choosing, running and paying for that monitor is
acksession's decision (the owner's of 2026-12-10, no mandatory vendor); until it is
made, a complete Pulse outage is an accepted risk (SECURITY.md, _What is still open_).

## Stopping without losing work

Every deploy stops the worker and starts a new one. `docker compose stop` sends
SIGTERM to PID 1 of each container, waits `stop_grace_period`, then sends SIGKILL.
On SIGTERM Celery does a _warm shutdown_: it takes no new task, finishes the ones
that are running, and exits. That saves the work only if the grace period is
longer than the longest task, and if the signal reaches Celery at all.

### The grace period

`flaky` answering after 20 s, one check queued by hand, the worker stopped 5 s
into it:

```bash
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' \
  -d '{"mode": "slow", "slow_seconds": 20}'
docker compose stop beat        # nothing else gets queued while measuring
docker compose exec api python manage.py shell -c \
  "from monitors.tasks import run_check; run_check.delay(8)"
sleep 5; time docker compose stop worker
```

| `stop_grace_period` | `stop` took | Exit code     | The check                      | Its lock                |
| ------------------- | ----------- | ------------- | ------------------------------ | ----------------------- |
| 80 s (the setting)  | 16.8 s      | 0             | finished and saved, 20,005 ms  | released                |
| 5 s                 | 5.4 s       | 137 (SIGKILL) | no row                         | left, 79 s still to run |

With 80 s, the worker's log, reduced to time and message (`worker: Warm shutdown`
is printed by Celery, not logged, so in the real output it is the one line that
is not JSON):

```
08:03:39 Task monitors.tasks.run_check[229b3530-...] received
worker: Warm shutdown (MainProcess)
08:03:59 monitor 8 outcome=up error=None
08:03:59 Task monitors.tasks.run_check[229b3530-...] succeeded in 20.019698635005625s: None
```

The stop returned when the check was done, not after 80 s. With 5 s the check was
killed with nothing saved, and its lock outlived it: the next check of that
monitor logged `monitor 8 is already being checked, skipping`, and the monitor
went unchecked until the lock expired.

So the grace period has to be longer than the longest task. Celery kills a
`run_check` at 75 s (`CHECK_TIME_LIMIT_S`: twice the largest `timeout_s`, plus a
margin), which makes 80 s enough whatever a target does. `api` gets 35 s, because
gunicorn waits up to 30 s for requests in flight. `deliveries` gets 145 s, longer
than an attempt's hard limit at most (a mail's 135 s: 13 SMTP reads of 10 s, and
5 s), so attempts finish and are recorded. `scheduler` gets 80 s, longer than a
tick's 60 s hard limit, so a running tick finishes. `tests/test_project_files.py`
fails if any of the four drops below what it has to exceed.

### PID 1

The signal goes to PID 1 only. If that is a shell, Celery never hears it: the
shell does not pass SIGTERM on, and as PID 1 it ignores a signal it has no handler
for. Docker then waits the whole grace period and kills everything. Timing
`docker compose stop worker` on an idle worker:

| `command:` for the worker                                    | PID 1    | `stop` took | Exit code |
| ------------------------------------------------------------ | -------- | ----------- | --------- |
| `["sh", "-c", "celery -A config --quiet worker; echo done"]` | `sh`     | 80.4 s      | 137       |
| `["sh", "-c", "celery -A config --quiet worker"]`            | `sh`     | 80.4 s      | 137       |
| `celery -A config --quiet worker` (the setting)              | `celery` | 2.2 s       | 0         |

Pulse was already on the right side of this. A `command:` string in Compose is
split into arguments, not handed to a shell, and the `Dockerfile` uses the JSON
form of `CMD`. The shell form to avoid is the Dockerfile's `CMD celery -A config
worker`, which Docker runs as `/bin/sh -c "..."`. To see what PID 1 is:

```bash
docker compose exec worker sh -c 'tr "\0" " " < /proc/1/cmdline'
```

### When the worker is killed anyway

A crash, an out-of-memory kill or a lost machine gives no grace period. Celery
acknowledges a message when a worker takes it, before running it, so the broker
considers a killed task done and never delivers it again:

- a `run_check` that was running is lost. The next interval's check replaces it,
  after the dead check's lock has expired (up to 90 s);
- a `send_delivery` that was running leaves its delivery `sending` until its
  lease runs out; within a minute the sweep queues it again and its claim takes
  it over (ADR 0062).

`task_acks_late` would acknowledge after the task returns instead. A killed
worker's message then stays unacknowledged, and Redis hands it out again once the
visibility timeout has passed, one hour by default. For `run_check` that changes
nothing: its message expires after `interval_s` and is dropped. For
`send_delivery` the delivery would go out, an hour late.

Late acknowledgement means a task can run twice: once before the kill and once
after redelivery. That is safe only for a task that is idempotent, which is why
a delivery is claimed under a lease before each attempt, and why the receiver
drops a repeat by its `webhook-id`. Pulse keeps the default and relies on the grace
period; why, and what would repair the lost alert better:
[ADR 0021](docs/adr/0021-early-ack-and-grace-period.md).

## flaky: a target you control

`flaky` is a tiny FastAPI app in `flaky/` that Pulse can monitor at
`http://flaky:8000/` (from inside Docker) or `http://localhost:8200/` (from your
laptop). Switch how it answers:

```bash
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "500"}'
```

| Mode   | `GET /` does                | Pulse reports                                                                           |
| ------ | --------------------------- | --------------------------------------------------------------------------------------- |
| `ok`   | 200                         | `outcome: up`, `ok: true`                                                               |
| `500`  | 500                         | `outcome: down`, `wrong_status`                                                         |
| `slow` | waits 10 s, then 200 (`"slow_seconds": 14` in the body changes the wait) | `timeout` with `timeout_s` below the wait; `degraded` with the wait below `timeout_s` and above the monitor's threshold (_Slow responses_) |
| down   | `docker compose stop flaky` | `dns`: a stopped container disappears from Docker's DNS, so the name no longer resolves |

`down` is deliberately not a mode: a crashed service doesn't answer politely, so
stopping the container is the realistic test. `docker compose start flaky` brings it back.

An answer that comes back after `timeout_s` is a `timeout` too, even when it is
whole: an empty body, or the answer to a `HEAD`, is never stopped by the deadline
between chunks of the body, so before outcomes such an answer passed
([ADR 0010](docs/adr/0010-check-deadline.md), amended 2026-12-02).

## shop: a target with real dependencies

`shop/` is a small Django app with its own Postgres (`shop-db`) and Redis
(`shop-redis`), run as a **separate Compose project** so it behaves like a service
someone else operates. Pulse reaches it as `http://shop:8000/` over the shared
`pulse-targets` network; from your laptop it is http://localhost:8300.

| URL        | Depth   | Checks                                      | Down when                  |
| ---------- | ------- | ------------------------------------------- | -------------------------- |
| `/health`  | shallow | nothing: the process answers                 | the container is gone      |
| `/ht/`     | deep    | Postgres `SELECT 1`, cache set/get, Redis `PING` (django-health-check) | any component fails → 500 |
| `/`        | real    | one query against the catalogue             | Postgres is gone           |

With `Accept: application/json`, `/ht/` returns one key per component:

```json
{"Database(alias='default')": "OK", "Cache(alias='default')": "OK", "Redis(db=0, host='shop-redis', port=6379)": "OK"}
```

Two monitors show the difference. The deep one asserts on the two components
that matter and ignores the status code, unless it is from 600 to 999: those are
invalid, and always `down` ([ADR 0037](docs/adr/0037-check-outcomes-and-expected-status.md)):

```bash
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @- <<'EOF'
{"name": "shop shallow", "url": "http://shop:8000/health", "team_id": null, "timeout_s": 5, "interval_s": 30}
EOF
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @- <<'EOF'
{"name": "shop deep", "url": "http://shop:8000/ht/", "team_id": null, "timeout_s": 5, "interval_s": 30,
 "assertions": {"Database(alias='default')": "OK", "Redis(db=0, host='shop-redis', port=6379)": "OK"}}
EOF
```

The Checkpoint 1 demo:

```bash
docker compose -f shop/compose.yaml stop shop-redis
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8100/t/my-team/monitors/<deep id>/check/      # ok: false, error_type: assertion_failed, status_code: 500
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8100/t/my-team/monitors/<shallow id>/check/   # ok: true
docker compose -f shop/compose.yaml start shop-redis
```

`docker compose -f shop/compose.yaml stop shop` takes both down; the shallow one
reports `connection_refused` or `dns`, depending on whether Docker still resolves the name.

## Networking

Inside a container, `localhost` means **that container**, not your laptop. So from
inside Pulse, `http://localhost:8000` is Pulse itself, not the shop that your
laptop reaches at `localhost:8300`.

Docker Compose gives each project its own network, and containers on the same
network reach each other by **service name** through Docker's built-in DNS. That is
why the `api` container reaches its database at `postgres:5432`. Pulse and `shop`
are separate projects, so they share one extra network, `pulse-targets`, created once
by hand (`docker network create pulse-targets`) and declared `external` in both files:

```yaml
# compose.yaml (Pulse)                 # shop/compose.yaml
services:                              services:
  api:                                   shop:
    networks: [default, monitoring]        networks: [default, monitoring]
networks:                              networks:
  monitoring:                            monitoring:
    name: pulse-targets                    name: pulse-targets
    external: true                         external: true
```

Only `api`, `worker` and `shop` join it, and only in development: on a production
host `compose.release.yaml` keeps `api` and `worker` on Pulse's own network. `shop-db` and `shop-redis` stay on shop's own
network: Pulse cannot reach them directly, exactly like a real dependency behind
someone else's service, and only learns about them through `shop`'s `/ht/`.

Monitor URLs are validated with a custom validator because Django's `URLValidator`
rejects hostnames without a dot (such as `shop` or `flaky`).

## Configuration

All settings come from environment variables in `.env` (never committed).
`.env.example` lists the variables of a development host with placeholder values,
`.env.production.example` those of a production host, and `.env.backup.example`
those of the off-site copy. Some of the off-site copy's provider logins, such as
`AWS_SESSION_TOKEN`, are in none of them: the row of `PULSE_BACKUP_OFFSITE_<restic's
name>` lists them.

| Variable               | Description                                                           |
| ---------------------- | --------------------------------------------------------------------- |
| `DJANGO_SECRET_KEY`    | Keys three HMACs: the names in Redis of an email's wrong-password count and of its password-reset count, and the password mark of a login waiting for its second-factor code. Nothing else is signed with it. Required. Rotating it: [SECURITY.md](SECURITY.md), _Secrets_, _Rotating DJANGO_SECRET_KEY_. |
| `DJANGO_DEBUG`         | `true` for local development, `false` otherwise. Defaults to `false`. |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hostnames Django will serve. Include `api` if Pulse monitors itself. Blank (the default): none, so every request is refused. |
| `WEB_CONCURRENCY`      | gunicorn worker processes in `api`. Defaults to `2`.                  |
| `PULSE_LOG_LEVEL`      | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, for every process. Defaults to `INFO`. |
| `PULSE_DEPENDENCY_TIMEOUT_S` | Seconds to wait for Postgres (any connection) or Redis (the `/ready` ping) before calling it unreachable, and each signal's budget in `/ready/pipeline`. 1–10, default `2`. |
| `PULSE_METRICS_TOKEN` | Shows which signal failed in `/ready/pipeline` to `Authorization: Bearer <it>`. Blank (the default): to nobody. At least 32 characters (`pulse.E041`); generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `POSTGRES_DB`          | Database name. Required.                                              |
| `POSTGRES_USER`        | Database user. Required.                                              |
| `POSTGRES_PASSWORD`    | Database password. Required.                                          |
| `POSTGRES_HOST`        | Database host. Required: `postgres` (the compose service name) inside Docker. |
| `POSTGRES_PORT`        | Database port inside the Docker network. Defaults to `5432`.          |
| `PULSE_FAIL_THRESHOLD` | Failed checks in a row before an incident opens. 1–10 and at most `PULSE_RAW_CHECK_DAYS`, default `3`. |
| `PULSE_OK_THRESHOLD`   | Successful checks in a row before it resolves. 1–10 and at most `PULSE_RAW_CHECK_DAYS`, default `2`. |
| `PULSE_RAW_CHECK_DAYS` | Days a check is kept as its own row before only its hour's sums remain. 1–365 and at least both thresholds, default `7`. |
| `PULSE_DAILY_ROLLUP_DAYS` | Days each monitor's daily figures (`check_days`) are kept: the reliability report reads no older period. 92–3660 (below 92, a day could go before the hourly rows it is summed from), default `400`, the current month and the 12 before it. Lowering it deletes the older days at the next hourly run; raising it keeps more from then on, never brings back what was deleted. Each day costs one row per monitor (200,000 rows for 500 monitors at 400 days). |
| `PULSE_LOW_COVERAGE_PERCENT` | The reliability report flags a monitor, a team or the organization whose coverage is below this percent (`low_coverage`, and a note). 50–100 (`pulse.E040`), default `90`. |
| `PULSE_BACKUP_INTERVAL_HOURS` | Hours between dumps, counted from 02:00 UTC (_Backups_). 1–168, default `24`. Up to this much data can be lost. With a number that divides 24 the dumps are at the same hours every day. `1` in `.env.production.example`, the proposed RPO (ADR 0052). Read by `backup` only, which refuses to start, naming it, outside the range. |
| `PULSE_BACKUP_KEEP_DAYS` | Days of dumps kept. 1–365, default `7`. After each dump, those older than the newest dump at least this many days older than it are removed, so one that old always stays: with daily dumps, 8. Read by `backup` only. |
| `PULSE_SIGNUP` | `closed` (default): `POST /signup` works only with an invitation, and the operator creates each organization (_Onboarding a customer organization_); without one it answers 403 `signup_closed`. `open`: anyone who reaches `/signup` creates an account and an organization, with no email verification, bounded only by `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` ([SECURITY.md](SECURITY.md), _1_). Which one an installation runs is the operator's choice; any other value stops api, worker, deliveries, scheduler and beat at start (pulse.E024). |
| `PULSE_BACKUP_OFFSITE_REPOSITORY` | In `.env.backup`, read by `backup` only, like every `PULSE_BACKUP_OFFSITE_*` (_The off-site copy_). restic's address of the off-site repository, any remote kind restic supports: `rest:`, `s3:`, `sftp:`, `b2:`, `azure:`, `gs:`, `swift:`. Blank, the default: no off-site copy. A local path, `rclone:` or another kind stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse, never printing the value. |
| `PULSE_BACKUP_OFFSITE_PASSWORD` | The repository's password; required with a repository. Losing it makes every copy unreadable: keep it in the secret store with a sealed copy apart. |
| `PULSE_BACKUP_OFFSITE_<restic's name>` | The storage's credentials, under restic's own names: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (both required with `s3:`), `AWS_DEFAULT_REGION`, `AWS_SESSION_TOKEN`, `RESTIC_REST_USERNAME`, `RESTIC_REST_PASSWORD`, `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY`, `AZURE_ACCOUNT_NAME`, `AZURE_ACCOUNT_KEY`, `AZURE_ACCOUNT_SAS`, `AZURE_ENDPOINT_SUFFIX`, `GOOGLE_PROJECT_ID`, `GOOGLE_APPLICATION_CREDENTIALS` (the JSON key's content, not a path), and Swift's `OS_*` and `ST_*` (the list is `RESTIC_BACKEND` in `backup/backup.py`). `.env.backup.example` lists the others but not `AWS_SESSION_TOKEN`, `AZURE_ACCOUNT_SAS` or `AZURE_ENDPOINT_SUFFIX`, and names `OS_*` and `ST_*` only as groups. A name restic does not read stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse. |
| `PULSE_BACKUP_OFFSITE_FETCH_ONLY` | `true` (or `1`, `yes`, `on`) on a machine that rehearses a restore with production's `.env.backup`: it lists and fetches copies, and never uploads, checks, prunes, unlocks or makes a repository, whatever its login may do. Blank or `false` (or `0`, `no`, `off`), the default: copies as above. Any other word stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse. |
| `PULSE_BACKUP_OFFSITE_SSH_KEY`, `PULSE_BACKUP_OFFSITE_SSH_KNOWN_HOSTS` | Both required with `sftp:`: the private key (in double quotes across its lines, or on one line with `\n`) and the server's `known_hosts` line. Written to files only while restic runs, mode 0600, outside the `backups` volume. |
| `PULSE_BACKUP_OFFSITE_KEEP_DAYS` | Days of copies kept off-site, counted back from the newest copy, pruned at most once a day. 0–3650, default `35`. `0` never prunes from Pulse (an append-only rest-server prunes on its own machine). |
| `PULSE_SIGNUP_LOCK_TIMEOUT_MS` | Milliseconds a signup waits for any lock (its turn to create its organization, they are created one at a time, or another signup with the same email) before answering 503. 100–30,000, default `2000`. |
| `CELERY_BROKER_URL`    | The queue. `redis://redis:6379/0` inside Docker. Required.            |
| `PULSE_DELIVERY_TIMEOUT_S` | Seconds each step of one attempt to a destination may take (connecting, sending, reading the answer; for a mail, each SMTP read, at most 10 s); a stalled attempt is stopped after twice this plus 5 s, a mail after 13 reads plus 5 s. 1–30, default `5` (`pulse.E028`). |
| `PULSE_DELIVERY_RETRY_MINUTES` | Minutes a delivery that keeps failing is retried, from its first attempt. 5–360, default `30` (`pulse.E029`); at most the age limit below (`pulse.E036`). |
| `PULSE_DELIVERY_MAX_AGE_HOURS` | Hours after its event that a delivery may still be sent; older ones are `expired`. 1–168, default `48` (`pulse.E030`). |
| `PULSE_REDIS_URL`      | Redis for the cache and the check locks. Defaults to `redis://redis:6379/1`, a different database from the broker's. |
| `PULSE_STATUS_CACHE_SECONDS` | Seconds a status page is served from the cache. 0–300, default `15`; `0` turns the cache off. |
| `PULSE_GRACE_DAYS` | Days a deleted monitor, destination or organization can be restored. 1–90, default `7`. Stored on what is deleted, as `purge_after`: changing it never shortens or extends what was already deleted. |
| `PULSE_PURGE_ENABLED` | The daily purge of what is past its grace period (_The purge_). `true` (default) or `false`: off, it logs what it would remove and removes nothing, and every start warns (`pulse.W004`) outside development. |
| `PULSE_SLUG_REUSE_DAYS` | Days a purged organization's slug stays held before anyone may take it (_The purge_). 30–3,650, default `90`. Stored on the row at the purge: changing it changes no hold already given. |
| `PULSE_JWT_SECRET`     | Signs access tokens. Required, at least 32 characters (`pulse.E006`), and it must differ from `DJANGO_SECRET_KEY`: nothing checks that, so generate each separately. Changing it makes every access token fail; refresh tokens keep working. After a leak: [SECURITY.md](SECURITY.md), _8. Using a stolen token_. |
| `PULSE_SECRETS_KEY`    | Seals the secrets Pulse keeps in the database: a webhook's or Slack destination's URL, a webhook's signing secret, and every account's second-factor (TOTP) secret. Required, a Fernet key (32 bytes in URL-safe base64); a process with a malformed one stops at start (`pulse.E026`), and with `DJANGO_DEBUG` off one with a placeholder key published in this repository, such as `.env.example`'s (`pulse.E033`). Kept apart from the dumps: without it a restored database's destinations cannot be read, nor its second factors checked (_The secrets key_). |
| `PULSE_SECRETS_KEY_PREVIOUS` | The key before a change, only to open what it sealed, until `make reencrypt-secrets` reports none remaining. Blank by default; set and not a Fernet key, it stops every process at start (`pulse.E027`). |
| `PULSE_JWT_TTL_SECONDS` | Seconds an access token is valid after `/login`, `/login/mfa`, `/token/refresh` or `/reauth`. 60–86400, default `900`. The session itself lasts 30 days, fixed. A session used within this time is spared by the limit of 10 sessions a person (up to 20). |
| `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` | Comma-separated hostnames on private addresses that alert destinations may point at (`catcher` in development). Default: none, and empty in production (`.env.production.example`). A separate list from monitors': a host monitors may check is not thereby allowed to receive alerts. A name here is trusted whatever it resolves to, so never list `api`, `postgres` or `redis` ([SECURITY.md](SECURITY.md), _3_). |
| `PULSE_SLACK_WEBHOOK_BASE` | What every Slack destination URL must start with. Default `https://hooks.slack.com/services/`; an `http(s)` URL with a host and a final `/`, or every process stops at start (`pulse.E035`). |
| `PULSE_ALLOWED_PRIVATE_HOSTS` | Comma-separated hostnames on private addresses that monitors may point at: your own targets, and `api` for Pulse itself (`flaky,shop,api` in development). Default: none. Empty in production (`.env.production.example`): every organization shares this list, so a client could probe whatever is on it ([SECURITY.md](SECURITY.md), _3_). |
| `PULSE_RATE_LIMIT_PER_MINUTE` | Requests per minute from one client address, on the API. 1–6000, default `60`. |
| `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` | The same, on `/login`, `/reauth` and `/signup` together; and, each with its own count, on `/login/mfa` and `/me/mfa/confirm` together, and on `/password-reset/confirm`. 1–60, default `5`. |
| `PULSE_WRONG_KEY_LIMIT_PER_MINUTE` | Well-formed API keys a minute from one address that are no usable key (unknown, revoked, expired). Over it, every key from that address, a valid one too, gets 429 until the next minute. 1–60, default `10`. |
| `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR` | Wrong second-factor codes an hour for one account, on every route that checks one (`/login/mfa`, `/reauth`, `/me/mfa/confirm`), from every address together. Over it, even the right code waits for the next hour (ADR 0056). 1–60, default `10` (`pulse.E038`). |
| `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE` | Wrong passwords a minute on `/login` for one email, from every address together, and on `/reauth` for one session. Over it, even the right password waits for the next minute. 1–60, default `10`. |
| `PULSE_NUM_PROXIES`    | Proxies in front of Pulse that add to `X-Forwarded-For`. 0–5, default `0`: the header is ignored. `1` behind one TLS proxy; `2` with a load balancer or CDN in front of that proxy (_Behind a TLS proxy_). |
| `PULSE_HTTPS`          | `true` only behind a TLS proxy that sets `X-Forwarded-Proto` (_Behind a TLS proxy_): plain HTTP is then redirected to HTTPS, except `/health` and `/ready`, and answers carry HSTS. Default `false`. |
| `PULSE_HSTS_SECONDS`   | With `PULSE_HTTPS`, seconds browsers keep to HTTPS for this host once they saw it. 0–63,072,000, default `31536000` (a year); `0` sends no HSTS. Without `includeSubDomains` or `preload` ([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md)). |
| `PULSE_EMAIL_HOST`     | The SMTP relay every message goes through (_Sending mail_). Blank (the default) turns mail off: nothing that sends mail works, and `make send-test-email` says so. `mailpit` in development. With `DJANGO_DEBUG` false, `mailpit` is a warning at start (`pulse.W001`). |
| `PULSE_EMAIL_PORT`     | The relay's port. 1–65,535, default `587`; usually `587` with `starttls`, `465` with `tls`; `1025` for Mailpit. |
| `PULSE_EMAIL_USER`     | The relay's login. Blank for none; Pulse logs in only when both it and the password are set. ASCII characters only (`pulse.E023`): SMTP sends the login in ASCII. |
| `PULSE_EMAIL_PASSWORD` | The relay's password: a secret, never logged ([SECURITY.md](SECURITY.md), _Secrets_, _The relay's password_). ASCII characters only (`pulse.E023`). |
| `PULSE_EMAIL_SECURITY` | `starttls` (default: plain connection, then STARTTLS, refused if the relay does not offer it), `tls` (encrypted from the first byte) or `none`. The relay's certificate is checked against its host name. `none` only with `DJANGO_DEBUG` true and no password (`pulse.E020`, `pulse.E021`). |
| `PULSE_EMAIL_FROM`     | The sender of every message: `alerts@example.com` or `Pulse <alerts@example.com>`, on a domain whose SPF, DKIM and DMARC name the relay. Required when `PULSE_EMAIL_HOST` is set. Quote it in `.env` when it has a space. |
| `PULSE_EMAIL_MAX_PER_MINUTE` | Messages a minute from the whole installation, every organization together; set it to the relay's own limit. 1–10,000, default `60`. Each organization also has `emails_per_hour`, 100 (`orgs/limits.py`). Over either, a message is held back and its caller told how long to wait. |
| `PULSE_PUBLIC_URL`     | Where people open Pulse, such as `https://pulse.example.com`: the links Pulse mails (a password reset, an invite) start with it, the token after a `#`. Scheme and host, an optional port, nothing after. Required when `PULSE_EMAIL_HOST` is set, and `https://` unless `DJANGO_DEBUG` is true (`pulse.E031`). `http://localhost:8100` in development. |
| `PULSE_PASSWORD_RESET_LINK_MINUTES` | Minutes a mailed password reset link works. 5–120, default `30` (`pulse.E032`). |
| `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` | Password reset requests an hour for one email, whether or not it has an account; over it the answer is still 202 and no mail goes. 1–20, default `3` (`pulse.E032`). |
| `COMPOSE_PROFILES`     | Read by Docker Compose, not Pulse. `demo` (in `.env.example`) also starts `catcher`, `flaky` and `mailpit`. Never on a production host, where `proxy` starts the shipped TLS proxy (_Behind a TLS proxy_). |

Read by Pulse, and not set by you in `.env`:

| Variable | Description |
| --- | --- |
| `PULSE_OPERATOR`, `PULSE_RAN_BY` | Set by `make` for one command: `OPERATOR=<your name>` becomes `PULSE_OPERATOR`, and your host login `PULSE_RAN_BY`. The operator commands and `backup.py` write them to the operator log; without them, the login the command runs as. |
| `PULSE_WEBHOOK_URL`, `PULSE_WEBHOOK_TIMEOUT_S`, `PULSE_ALERT_MAX_ATTEMPTS` | Retired: no longer read, only noticed. Pulse starts and names each at every start (`pulse.I001`, `pulse.W002`, `pulse.W003`, _Troubleshooting_); remove them from `.env` once the release before is no longer needed for a rollback. |

Read by Docker Compose on a production host only (`compose.release.yaml` and the
proxy), never by Pulse: `.env.production.example` has them, `.env.example` does not.
What each one does on the host: [docs/DEPLOY.md](docs/DEPLOY.md),
[ADR 0053](docs/adr/0053-deployment-artefact.md).

| Variable | Description |
| --- | --- |
| `PULSE_VERSION` | The released tag the host runs. Required on a production host; without it the make targets run the development stack. |
| `PULSE_REGISTRY` | Where the images are pulled from, without a trailing `/`. Default `ghcr.io/wbaghdadi20`. |
| `PULSE_BACKUP_VERSION` | The `pulse-backup` tag, when it must differ from `PULSE_VERSION`: only to roll back to v0.2.0, which published none. Unset by default. |
| `PULSE_API_MEMORY`, `PULSE_WORKER_MEMORY`, `PULSE_DELIVERIES_MEMORY`, `PULSE_SCHEDULER_MEMORY`, `PULSE_BEAT_MEMORY`, `PULSE_REDIS_MEMORY`, `PULSE_BACKUP_MEMORY`, `PULSE_PROXY_MEMORY` | The memory a container may use before it is killed and restarted, in Docker's units (`512m`, `1g`). Defaults `512m`, `960m`, `768m`, `256m`, `192m`, `128m`, `128m`, `128m`. Postgres has none. |
| `PULSE_WORKER_CONCURRENCY` | Checks (and periodic jobs) the worker runs at once, on a release host; `deliveries` runs 4 at once whatever it says. Default `4`. Raise `PULSE_WORKER_MEMORY` with it. |
| `PULSE_DOMAIN` | The host name the shipped proxy serves and gets a certificate for. Required with `COMPOSE_PROFILES=proxy`; the proxy stops at start without it. |
| `PULSE_PROXY_TLS` | Where the shipped proxy's certificate comes from: `acme` (Let's Encrypt; public DNS and port 80 needed) or `internal` (Caddy's own authority, not trusted by browsers: staging). Required with `COMPOSE_PROFILES=proxy`, no default. |
| `PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT` | The host ports the shipped proxy answers HTTP and HTTPS on. Defaults `80` and `443`; keep them on a real host: Let's Encrypt (`acme`) reaches the host on 80 and 443, and the proxy's redirect to HTTPS names no port. Other values are for a test machine where those ports are taken, such as CI. |

A production host starts from `.env.production.example` instead
(`cp .env.production.example .env`): the same variables, with `DEBUG` off, an empty
private-host allow-list, `PULSE_HTTPS=true`, one proxy, mail off until a relay is
set (`starttls`), and the secrets blank. Until each blank one is set, `api`, `worker`, `deliveries`, `scheduler` and `beat`
stop at start, naming it. `make deploy-check` then says whether `.env` is fit for
production.

Parsing is done by the typed readers in `config/env.py` (`env_str`, `env_bool`,
`env_int`, `env_list`): a blank value counts as unset, a boolean accepts only
`true`/`false`/`1`/`0`, and a value that can't be parsed fails at startup with the
variable's name. `tests/config/` covers them with Hypothesis. A value that parses
but is outside the range in the table stops `api`, `worker`, `deliveries`, `scheduler` and `beat` as they
start, with its `pulse.E0xx` line (_Troubleshooting_).

An organization's own limits are not variables: every organization has the defaults
in `orgs/limits.py` ([ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)),
changed there until limits are stored per organization: 50 API keys, 120 requests a
minute with one key and 600 with all of them, 100 mails an hour, 3 resends of one
invite an hour, 2 deliveries sent at once and 600 attempts an hour, and one test of a
destination a clock minute and ten a clock hour (`destination_pings_per_minute`,
`destination_pings_per_hour`; the test at its creation is not counted, _Alert
destinations_), and 60 deliveries sent again by hand a clock hour
(`manual_retries_per_hour`, _The delivery log_).

### The secrets key

`PULSE_SECRETS_KEY` seals every secret Pulse keeps in the database: the
destinations' webhook URLs, webhook secrets and Slack URLs, and every account's
second-factor (TOTP) secret ([ADR 0046](docs/adr/0046-destinations.md),
[ADR 0056](docs/adr/0056-mfa.md)). Each installation makes its own, once,
on the host, with the host's own Python (no stack or package needed):

```bash
python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

`secrets.token_bytes(32)` is 32 random bytes; `base64.urlsafe_b64encode(...)`
turns them into a Fernet key, which `.decode()` prints as the 44 characters to
paste into `.env` as `PULSE_SECRETS_KEY=`. Keep a copy where the other keys are kept, never with the
dumps: the dumps hold the sealed secrets, and the two together open them.

**Lost.** With every copy of the key gone, no webhook or Slack destination can
be read or sent to, and no authenticator app's code can be checked: `/login/mfa`
and `/reauth` answer 503 to an app's code, and the api logs `mfa secret
unreadable` at ERROR. A new key lets Pulse start; each of those destinations is
then entered again, and a webhook's receiver given its new secret. Each person
with a second factor logs in with one of their recovery codes, which are not
sealed, and moves the factor to their phone again (_API_, _A second factor_, "A new
phone"); one with no recovery code left asks the operator for
`make mfa-reset` (_Resetting someone's second factor_). `make check-secrets`
counts the secrets that do not open.

**Changing it**, after a leak or on a schedule. Each step on the host, in the
checkout:

1. In `.env`, set `PULSE_SECRETS_KEY_PREVIOUS` to the current key and
   `PULSE_SECRETS_KEY` to a new one (generated as above). Undo: put the old key
   back in `PULSE_SECRETS_KEY` and blank `PULSE_SECRETS_KEY_PREVIOUS`.
2. `make up`. Restarts `api`, `worker`, `deliveries`, `scheduler` and `beat` with both keys: new secrets
   are sealed with the new key, old ones still open with the previous. Undo: the
   undo of step 1, then `make up`; nothing sealed under the new key yet opens
   without it, so do this only before step 3.
3. `make reencrypt-secrets OPERATOR=<your name>`. Seals every secret again with
   the new key, first the accounts' second factors in `public`, then organization
   by organization, and prints `public: reencrypted <n>`, then
   `<public id>: reencrypted <n>` for each organization, then
   `remaining under another key: <n>`; each batch of up to 500 secrets moved
   gets a `secrets.reencrypted` entry in the operator log, with your name and
   its count, written with the batch. Safe to run
   again. A secret no key opens is named in an ERROR line of its output, with its
   organization and id, and the command fails.
   Undo: in `.env`, swap the values of `PULSE_SECRETS_KEY` and
   `PULSE_SECRETS_KEY_PREVIOUS`, then `make up`, then
   `make reencrypt-secrets OPERATOR=<your name>`.
4. Once it printed `remaining under another key: 0`: blank
   `PULSE_SECRETS_KEY_PREVIOUS` in `.env`, then `make up`. Undo: set it again,
   then `make up`.

**After a leak**, the steps above are not enough on their own. A dump taken
before the change (kept `PULSE_BACKUP_KEEP_DAYS` days, and any copy made of it)
still opens with the leaked key. So when the key leaked together with a dump, the
database or the host, treat every webhook URL, webhook secret and Slack URL as
known: replace each at its source (a new Slack incoming webhook; for a webhook, a
new signing secret, which until secrets can be rotated means deleting the
destination and creating it again, and a new URL when its token is in the URL),
then change the key as above. Treat every second-factor secret as known too: the
factor then stands only on the password, so ask every person with one to move it
to a new secret (_API_, _A second factor_, "A new phone", with the same app).

**Upgrading to the release that brings it.** `PULSE_SECRETS_KEY` is required
from that release on: set it in `.env` before the new release starts, or `api`,
`worker`, `deliveries`, `scheduler` and `beat` stop at start naming it.

## Behind a TLS proxy

Pulse never ends TLS itself. On a production host the API must sit behind TLS:
a proxy in front of it ends it,
and `PULSE_HTTPS=true` tells Pulse to trust it
([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md)). Which proxy
is the host's choice: the shipped one (_The shipped proxy_, below), or your own,
which must do what this list says.

What the proxy must do:

- end TLS for Pulse's host name, and answer plain HTTP on port 80 with a redirect to HTTPS;
- pass the `Host` header as the client sent it;
- set `X-Forwarded-Proto` to `https`, replacing any the client sent;
- add the client's address to `X-Forwarded-For`;
- reach the api at `127.0.0.1:8100` from the host, or at `api:8000` from a container on
  `pulse_edge`, the network the release overlay gives the api for its proxy. The api is
  published on the host's loopback only.

Only the proxy may reach the api. With `PULSE_HTTPS=true` Pulse believes the
`X-Forwarded-Proto` it receives, and with `PULSE_NUM_PROXIES` above 0 the
`X-Forwarded-For`. So whoever else reaches gunicorn directly can claim HTTPS, and any
client address, which escapes the rate limits per address (SECURITY.md, _4_). Three
things keep it that way on a production host:

- Never publish the api on another address.
- Docker Engine 28.3.3 or later (`docker version --format '{{.Server.Version}}'`).
  Before 28.0.0, machines on the same network segment as the host (behind the same
  switch) can reach ports published on `127.0.0.1`
  ([Docker's note](https://docs.docker.com/engine/network/port-publishing/)). From
  28.2.0 to 28.3.2, a firewalld reload opens them again
  ([CVE-2025-54388](https://github.com/advisories/GHSA-x4rx-4gw3-53p4)). On an older
  engine that cannot be upgraded yet, drop packets to the loopback that arrive on any
  other interface. Typed on the host as root:
  `iptables -t raw -I PREROUTING ! -i lo -d 127.0.0.0/8 -j DROP` (`-t raw`: before
  Docker's rules; `-I`: first in the chain; `! -i lo`: not from the host itself;
  `-d 127.0.0.0/8`: to a loopback address). Check: `iptables -t raw -S PREROUTING`
  prints `-A PREROUTING -d 127.0.0.0/8 ! -i lo -j DROP`. Undo: the same line with `-D`
  in place of `-I`. It lasts until the next reboot unless the host's firewall tool saves
  it; upgrading is the lasting fix. The rule and its undo were tried in a container's own
  network, not on a host with an older engine.
- Nothing but the proxy and `api` joins `pulse_edge` (the release overlay puts `api`
  there), and nothing outside Pulse joins `pulse_default`. A proxy in a container
  joins `pulse_edge`. `pulse-targets`, for monitored containers on private addresses
  (_Networking_), is development's: on a production host `compose.release.yaml`
  takes `api` and `worker` off it, so a container there cannot reach `api:8000`.

What `PULSE_HTTPS=true` does in Pulse: a request that did not come through HTTPS
(no `X-Forwarded-Proto: https`) is answered `301` to the same URL in `https://`,
before anything else, except `/health` and `/ready`, which Docker's health check and
monitors call directly over HTTP. Answers over HTTPS carry
`Strict-Transport-Security: max-age=<PULSE_HSTS_SECONDS>`, the links Pulse builds
(pagination's `next` and `previous`) start with `https://`, and the CSRF cookie is
sent over HTTPS only.

The first time, on the production host, in the repository's root folder:

1. In `.env`: `PULSE_HTTPS=true`, `PULSE_HSTS_SECONDS=3600` (an hour, while you
   check), `PULSE_NUM_PROXIES=1` (`2` with a load balancer or CDN in front of
   your own proxy; never in front of the shipped one), and the host name in `DJANGO_ALLOWED_HOSTS`, next to `localhost`
   (`DJANGO_ALLOWED_HOSTS=pulse.example.com,localhost`).
   **Undo: `PULSE_HTTPS=false` in `.env`, then `make up`.**
2. `make deploy-check`: prints `System check identified no issues (2 silenced).`
3. `make up`. **Undo: as in step 1.**
4. The checks below. Then `PULSE_HSTS_SECONDS=31536000` in `.env`, and `make up`.
   **Undo: set it back and `make up`; a browser that saw the longer value keeps to
   HTTPS until it runs out.** That is why it starts at an hour: HSTS cannot be taken
   back from browsers that saw it.

The checks, typed on the production host, with your host name in place of
`pulse.example.com` and an organization's slug in place of `acme`. They talk to the
api directly and send what the proxy would:

```bash
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: pulse.example.com' http://localhost:8100/t/acme/status
curl -sI -H 'Host: pulse.example.com' -H 'X-Forwarded-Proto: https' http://localhost:8100/health | grep -i strict-transport-security
```

The first prints `301 https://pulse.example.com/t/acme/status`: Pulse redirects what
did not come through HTTPS. The second prints
`Strict-Transport-Security: max-age=3600` (the value of `PULSE_HSTS_SECONDS`).

Then the same through the proxy, from any machine:

```bash
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://pulse.example.com/t/acme/status
curl -sI https://pulse.example.com/health | grep -i strict-transport-security
curl -s -H "Authorization: Bearer $TOKEN" 'https://pulse.example.com/t/acme/monitors/?limit=1' | python3 -c 'import json, sys; print(json.load(sys.stdin)["next"])'
```

The first prints `301 https://pulse.example.com/t/acme/status` (from Pulse or your
proxy; the shipped one answers `308`). The second prints the HSTS line. The third, with an access token
(`TOKEN`, from `/login`) of a member of an organization with two monitors or more,
prints a `next` link that starts with `https://`. An `http://` link there means the
proxy does not send `X-Forwarded-Proto`.

### The shipped proxy

`compose.yaml` has an optional `proxy` service: Caddy, pinned by digest, with
`deploy/Caddyfile`. It is off until `.env` sets `COMPOSE_PROFILES=proxy`; a host
behind a proxy or load balancer of its own leaves it off, and sets
`PULSE_NUM_PROXIES` to the number of proxies in front of Pulse. With it on:

- it answers ports 80 and 443 (`PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT`)
  on every IPv4 address of the host, redirects HTTP to HTTPS (`308`), and forwards
  to `api:8000` over a network of its own, `pulse_edge`, which only `api` joins: it
  cannot reach Redis or Postgres. HTTP/1.1 and HTTP/2;
- IPv4 only: Docker hands an IPv6 connection to a published port through its
  userland proxy, and Caddy would see Docker's gateway instead of the client, so
  every IPv6 client would share one address and one rate limit. Give `PULSE_DOMAIN`
  an A record and no AAAA record. That a client on another machine reaches Caddy
  with its own IPv4 address is Docker's documented NAT behaviour, not tried here:
  docs/DEPLOY.md, _The proxy check_, step 4 checks it on the host;
- it gets and renews the certificate for `PULSE_DOMAIN` itself: from Let's Encrypt
  with `PULSE_PROXY_TLS=acme` (the name must resolve to the host and port 80 be
  reachable), or from its own authority with `internal`, for a staging host without
  public DNS. Which authority to use is the operator's choice; another one, or a
  certificate of your own, means a proxy of your own. Certificates and the ACME
  account stay in the volume `caddydata`;
- it replaces any `X-Forwarded-For` and `X-Forwarded-Proto` the client sent with its
  own (no `trusted_proxies` in the Caddyfile), so `PULSE_NUM_PROXIES=1` is right.
  For the same reason it does not go behind a load balancer or CDN: every client
  would look like the load balancer, and share one rate limit;
- it stops at start, naming the setting, while `PULSE_DOMAIN` or `PULSE_PROXY_TLS`
  is missing.

Turning it on, its checks and what to do when the certificate fails:
[docs/DEPLOY.md](docs/DEPLOY.md#the-proxy-check). CI's `compose` job runs it with
`internal` on every pull request: redirect, HSTS, a forged `X-Forwarded-For` not
believed. Why Caddy, and the other options: [ADR 0053](docs/adr/0053-deployment-artefact.md).

## Sending mail

Pulse sends mail through one SMTP relay the operator chooses: a company
workspace's relay, Amazon SES, Postmark or another; every provider speaks SMTP
([ADR 0045](docs/adr/0045-outgoing-email.md)). It mails password reset links and
their notices, invites (_People_), second-factor notices, alerts to email
destinations (_Alert destinations_) and `make send-test-email`'s message.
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
   _Troubleshooting_). Undo: the `.env` of before, then `make up`.
5. **Try it**: `make send-test-email TO=<your address>`. It prints
   `relay answered 250` with the relay's words, and the `Message-ID`, and the message
   reaches your mailbox. If it ends with `MailRefused` or `MailUnavailable`:
   [DEBUGGING.md](DEBUGGING.md), _Mail is not arriving_. Undo: none, the message is
   sent.
6. **Check the domain**: in the received message's headers ("Show original"),
   `Authentication-Results` must say `spf=pass`, `dkim=pass` and `dmarc=pass`, and
   the message must not be in spam. A `fail` is step 2's: fix the record, wait for
   its TTL, and send again.

In development nothing needs setting: `.env.example` points Pulse at Mailpit, whose
page is http://127.0.0.1:8025 (_Development_).

## Troubleshooting

- **`port is already allocated`**: another program (often another Compose stack) is using
  8100 or 5433. Stop it, or change the host port in `compose.yaml`.
- **The app container keeps restarting or exits**: check `docker compose logs api`.
  `config.env.EnvError: <NAME> is not set` means that variable is missing from `.env`.
- **`up --wait` fails with `container pulse-api-1 is unhealthy`** (or `worker`, `deliveries`, `scheduler`, `beat`),
  within seconds, and `docker compose ps` shows it `Restarting`: the process exits at
  start and Docker starts it again, in a loop (`restart: unless-stopped`). Measured
  with `PULSE_FAIL_THRESHOLD=8`: `up -d --wait` exited with 1 after 8 s. The reason is
  in `docker compose logs api`, on every try: a `(pulse.E0nn)` line for a setting out
  of its bounds, or `<NAME> is not set` for a missing one. Fix `.env` and run the same
  `up` again.
- **`PULSE_WEBHOOK_TIMEOUT_S is no longer read` (`pulse.W002`) or
  `PULSE_ALERT_MAX_ATTEMPTS is no longer read` (`pulse.W003`)**: a warning; Pulse
  runs. Alerts go to destinations now: set `PULSE_DELIVERY_TIMEOUT_S` or
  `PULSE_DELIVERY_RETRY_MINUTES` if you need other than their defaults, and remove
  the old line from `.env`: while it is there, `make deploy-check` fails.
- **`PULSE_WEBHOOK_URL is no longer read: alerts go to each organization's
  destinations.` (`pulse.I001`)**: information, at every start and in `make
  deploy-check`, which still passes (`System check identified 1 issue (2
  silenced).`). Nothing is sent to that URL. Each organization's owner or an admin
  creates its destinations (_Alert destinations_); one with none is not alerted.
  Keep the line until the next release, so the previous version starts on a
  rollback; then remove it.
- **Behind the proxy, every page redirects to itself until the browser gives up**
  (`ERR_TOO_MANY_REDIRECTS`): `PULSE_HTTPS` is `true` but the proxy does not send
  `X-Forwarded-Proto: https`, so Pulse sees plain HTTP every time. Make the proxy set
  it (_Behind a TLS proxy_), or set `PULSE_HTTPS=false` and `make up` until it does.
- **`https://localhost/...` after a redirect, in development**: `PULSE_HTTPS=true` in a
  development `.env`. It belongs behind a TLS proxy only: set it to `false` and `make up`.
- **`migrate` fails after pulling D8** (`InconsistentMigrationHistory`, or
  `column "owner_id" ... contains null values`): the user model changed and
  monitors now need an owner, so a database from before D8 cannot be migrated.
  Reset it with `docker compose down -v`, start the stack and run `migrate_all`.
- **`migrate_all` stops at `orgs.0007_membership_roles`** with `could not create
  unique index "uq_membership_one_owner"`: an organization has two owners, which
  only the load-test seed of before roles made (LOADTEST.md: seed that database
  again). Elsewhere, `make psql`, then
  `SELECT o.slug, m.id, m.user_id FROM memberships m JOIN organizations o ON o.id = m.organization_id WHERE m.role = 'owner' AND m.organization_id IN (SELECT organization_id FROM memberships WHERE role = 'owner' GROUP BY 1 HAVING count(*) > 1);`
  lists each such organization's owners by slug, membership id and account id;
  keep its real owner, and make each other one an admin with
  `UPDATE memberships SET role = 'admin' WHERE id = <membership id>;`, then
  `make migrate` again. The index is created in
  `public` before any organization's schema is migrated, so nothing else has
  changed.
- **A monitor's `interval_s` is higher after `make migrate`**: its `timeout_s` was not
  below it, so `monitors.0013` set it to `timeout_s + 1`. The old value is only in
  that command's output, one line per monitor: save it. A PATCH of both fields sets
  a lower one.
- **A monitor's `interval_s` is lower after `make migrate`**: it was above 86,400 s,
  so `monitors.0015` set it to 86,400 and its next check to within 24 hours. The
  old value is only in that command's output, one line per monitor with its schema
  first (`org_17: monitor 7: interval_s 600000 -> 86400, above the maximum of
  86400`), under `migrate_all`'s line naming that schema's organization
  (`org_17: acme (0b9c6f2e-...)`): save it. Nothing tells the monitor's contact.
- **After pulling organizations (the Tenancy task)**, a database from before
  cannot be migrated: its monitors are in `public`, and `migrate_all` refuses it
  with `This database is from before organizations`. Recreate it, which deletes its data:
  `docker compose down -v`, then `docker compose run --build --rm api python manage.py migrate_all`
  (Quick start, step 4). `make up` runs the second command too. A kept test
  database is from before too: run the tests once with `--create-db`.
- **After pulling the change that names schemas after ids** (`orgs.0006`): stop
  everything, then start again, so no running process holds an old schema name:
  `make down`, then `make up`, which runs `migrate_all` in a container of its own
  before it starts the stack. Not `make migrate`: it runs inside the running `api`.
  `migrate_all` renames each organization's schema from `org_<slug>` to
  `org_<id>` and gives each organization its public id; a task queued before is
  logged at ERROR, `no organization has the schema org_acme`, and runs nothing. So
  an alert whose delivery was queued or waiting for a retry when everything
  stopped stays `pending` until the sweep, every minute, queues each delivery
  more than 2 minutes past its due time again (ADR 0062). A
  kept test database is migrated by the tests themselves; if they fail on it:
  `make test ARGS=--create-db`. The load-test database:
  `make loadtest-down`, then `make loadtest-up` and `make loadtest-seed`.
- **`api`, `worker`, `deliveries`, `scheduler` or `beat` exits as it starts, with `Pulse's settings are out
  of their bounds` and a `(pulse.E0xx)` line**: a value in `.env` is outside its
  bound, and the line names it with a hint. `docker compose ps -a` shows the
  container as `Exited`: `worker`, `deliveries`, `scheduler` and `beat` with code 1; `api`, when it runs the
  image's gunicorn (a release, or CI), with 3 (gunicorn's "Worker failed to boot")
  or 1 (two of its workers failed at the same moment). In development `api` runs
  `runserver` instead (`compose.override.yaml`), which prints the same lines in a
  `SystemCheckError` traceback and keeps running without serving: it shows as `Up`.
  `docker compose logs {api|worker|deliveries|scheduler|beat}` prints the message. Fix the value in
  `.env`, then start again: `make up` in development, where it stops earlier, at
  `migrate_all`, with the same line; for a release too, `make up` with `PULSE_VERSION`
  set (_Running one_).
- **`(pulse.W001)` in the log of `api`, `worker`, `deliveries`, `scheduler` or `beat` at start**: `DJANGO_DEBUG`
  is false and `PULSE_EMAIL_HOST` is `mailpit`, so production mail would go to the
  development catcher, which a production host does not run. Pulse starts anyway.
  Set the relay (_Sending mail_, steps 3 and 4).
- **`(pulse.W004)` in the log at start**: `PULSE_PURGE_ENABLED=false` outside
  development. Pulse starts, and what was deleted is kept past its grace period:
  the purge only logs what it would remove (_The purge_). Set it back to `true` in
  `.env`, then `make up`, once the purge may run again.
- **Every process stops at start with `(pulse.E042) public.<table> has the name of
  a tenant app's table`**: a table of an organization's schema was made in
  `public`, by a migration or a statement typed in `make psql` without a search
  path. Pulse refuses to serve until it is gone: [DEBUGGING.md](DEBUGGING.md),
  _A process stops at start with pulse.E042_, finds out what it is and removes it.
- **`make up` stops at `migrate_all` with `(pulse.E014)`**: a threshold is more
  than `PULSE_RAW_CHECK_DAYS`, so a monitor checked once a day might never reach it
  (_Choosing N and M_). Follow the hint: lower the threshold in `.env`, or raise
  `PULSE_RAW_CHECK_DAYS` (each extra day keeps one more day of raw check rows). A
  `PULSE_RAW_CHECK_DAYS` of 1 or 2 is refused for the same reason with the default
  thresholds, 3 and 2. To check the edited `.env` without starting anything:
  `docker compose run --build --rm api python manage.py check --tag pulse_settings`
  (`--rm` removes the container afterwards; `--tag pulse_settings` runs only the
  settings checks, the ones `api`, `worker`, `deliveries`, `scheduler` and `beat` run as they start; it
  prints `System check identified no issues` when the values fit). Then `make up`.
- **CI fails at "API schema is current"**: with a warning that names a view, that
  view's method has no `extend_schema`; document it in its app's `openapi.py`. With
  a diff, `docs/openapi.yaml` is not what the code generates: run `make openapi`
  and commit the file. Locally, a file whose content is stale also fails
  `tests/core/test_docs_routes.py`, which compares `/schema` with it.
- **`/docs` is a blank page**: the browser did not get its files from
  `/static/`. With `DJANGO_DEBUG=true` (development) they are read from the
  installed packages: `docker compose exec api pip show drf-spectacular-sidecar`
  should print its version; if not, `make up` rebuilds the image with it. In the
  runtime image they come from `/static`, filled when the image is built:
  `docker build --tag pulse:runtime .`, then `docker run --rm pulse:runtime ls /static`
  should list `drf_spectacular_sidecar` (`--rm` removes the container afterwards).
- **`migrate_all` stops with `migrate_all changed nothing: this version refuses
  <n> monitors`**, or the preflight with `migrate_all would migrate nothing`
  (`make up` stops the same way, since it runs `migrate_all` first): each line
  below it names one monitor,
  `<slug>, monitor <id>: <what is refused>`, and no schema was migrated. For
  `a user name or password in its URL`: every member of the organization can read
  a monitor's URL, so it may no longer carry them (SECURITY.md, _Secrets_, _In a
  monitor's URL_). Tell the organization: with the version that is running, the
  monitor's contact sends `PATCH /t/<slug>/monitors/<id>/` with a `url` without
  them, or deletes the monitor. Its target may then answer 401 and the monitor
  go down, until it can be checked without them. A monitor nobody reaches
  through the API (it has no contact) has them removed by the operator, without
  reading them: `make psql`, then, with the slug and the id from the line,

  ```sql
  SELECT set_config('search_path', schema_name, false) FROM organizations WHERE slug = '<slug>';
  UPDATE monitors SET url = regexp_replace(url, '^([a-z]+://)[^/?#]*@', '\1', 'i') WHERE id = <id>;
  ```

  The first line puts the session in that organization's schema (`false`: for
  the rest of the session, not only this transaction); the second
  keeps the URL's scheme (`([a-z]+://)`, given back as `\1`) and drops what
  follows it up to the last `@` before the first `/`, `?` or `#` (`[^/?#]*@`;
  `'i'`: a scheme in any case). `\q` leaves. Undo: none; the old URL is gone, as intended. Then `make preflight`
  (for a release, step 2 of _Running one_) until it prints
  `Nothing to refuse`, and carry on.

  For `an expected status outside 200 to 599`: the monitor expects a code from
  100 to 199, which a final answer never has, so it has never passed unless it
  has `assertions`, which ignore the status (or a code outside 100 to 599,
  written around the API). This version expects classes and codes from 200 to
  599 only (_The expected status_). Tell the organization: with the version that
  is running, someone who may change the monitor sends
  `PATCH /t/<slug>/monitors/<id>/` with the code its URL answers,
  `{"expected_status": 200}`, or deletes the monitor. Once the new version runs
  (the preflight was skipped), that organization's monitor routes answer 500
  until it is migrated, so only the operator can change it. The operator, with
  `make psql` and the slug and the id from the line:

  ```sql
  SELECT set_config('search_path', schema_name, false) FROM organizations WHERE slug = '<slug>';
  SELECT expected_status FROM monitors WHERE id = <id>;
  UPDATE monitors SET expected_status = 200 WHERE id = <id>;
  ```

  The first line puts the session in that organization's schema; the second
  prints the code it expects now, to note for the undo; the third makes it
  expect 200, so it passes once its URL answers 200. Undo: the same `UPDATE`
  with the noted code. Then `make preflight` until it prints `Nothing to refuse`,
  and carry on.
- **`make preflight` fails with `The preflight failed in <slug>` and `a lock was
  not granted within 5000 ms`**: another `migrate_all`, or
  `make restore-tenant-undo` dropping that organization's schema, holds one of its
  tables. Nothing was migrated. Run it again once that is over; `make migrate`
  and `make up` stop the same way, with the same line.
- **`make migrate` fails with `a lock was not granted within 5000 ms`**: a backup
  is running (`make logs SERVICE=backup` shows when it is done), or a long
  transaction holds the table of the schema it names. The migration of that schema
  was rolled back, and the schemas after it were not started. Run `make migrate`
  again once the dump is written. `make up` runs the same command first and stops
  the same way during a dump (at 02:00 UTC, by default): run it again too.
- **`roll_up_checks skipped acme (<public id>): waited 1000 ms for a lock`** in the
  worker's log:
  a migration held one of that organization's tables during the roll-up. Nothing
  is lost: the next hourly run sums up those hours too.
- **`backup not started: PULSE_BACKUP_INTERVAL_HOURS=... is out of range: 1 to 168`**
  in `make logs SERVICE=backup`, or the same for `PULSE_BACKUP_KEEP_DAYS` (1 to
  365), or `... is not a whole number`: the value in `.env` is outside the range in
  _Configuration_. Correct it, then `make up`.
- **`dump failed:` in `make logs SERVICE=backup`, or `backup` unhealthy**: the
  reason follows (a wrong `POSTGRES_PASSWORD`, `No space left on device`,
  `timed out after 10800 s`). The earlier dumps are kept; `make backups` lists
  them, and `make backup` tries again at once. `backup` is healthy again at the
  next check after a dump succeeds. Unhealthy just after an upgrade, with
  `Refused: usage` in `docker inspect`'s health log: the `backup` image was built
  before `backup.py health` existed; `make up` builds it again.
- **`dump ... not removed:` in `make logs SERVICE=backup`**: an old dump could not
  be deleted (the reason follows); the new dump was made. It is tried again after
  the next dump.
- **Signup answers 403 `signup_closed`**: sign-up without an invitation is closed
  (`PULSE_SIGNUP=closed`, the default). Create the organization with
  `make create-organization` and sign up with its invitation token
  (_Onboarding a customer organization_), or join another with an invite's token.
- **Signup answers 503**: with `Retry-After: 5`, other signups were being created,
  or another with the same email had not finished, and this one waited longer than
  `PULSE_SIGNUP_LOCK_TIMEOUT_MS`; try again. With
  `Retry-After: 30`, the template schema is missing, or behind or ahead of the
  code that is running (the log says which, under `organization not created`):
  `make migrate` with the deployed code, or finish the deploy.
- **A monitor on `http://api:8000/ready` reports `wrong_status` with 400**: `api`
  is missing from `DJANGO_ALLOWED_HOSTS`. `blocked` means it is missing from
  `PULSE_ALLOWED_PRIVATE_HOSTS`.
- **A monitor on an `https` URL reports `tls`**: the service's TLS handshake
  failed. Its certificate is expired, self-signed, or for another name, or the
  server and Pulse share no TLS version. The check is `down`. It is usually the
  service's failure; a proxy or firewall on the path that cuts handshakes gives
  `tls` too, so check the certificate first, then the path.
- **`denied` when pulling `ghcr.io/wbaghdadi20/pulse` or `pulse-backup`**: both
  packages are public (_Releases_), so the name is wrong (`PULSE_REGISTRY`, or
  `pulse-backup` for v0.2.0, which published none: docs/DEPLOY.md, _Running one_), or
  the package was made private and the host has no login (docs/DEPLOY.md, _The
  host_).
- **`denied: permission_denied` in the release workflow**: the job that pushes
  needs `permissions: packages: write`.
- **CI fails on something that passes locally**: read the failing step's log. The
  usual cause is an environment variable, or a host that is `localhost` on the
  runner and a service name in Compose.
- **401 on every request**: the access token expired (15 minutes by default):
  refresh it or log in again. Or its session ended: 30 days after the login, or
  revoked because one of its refresh tokens was sent twice (a `refresh token
  reused` warning in the api's log). Log in again.
- **429 Too Many Requests**: the rate limit. `Retry-After` says how many seconds
  are left in the minute. A 429 on `/login` with the right password, from an
  address that has not tried 5 times: someone has made 10 wrong guesses at that
  email this minute. `GET /me/activity`, once logged in, shows them as
  `login_failed` with their addresses. On `/reauth`, a 429 is either 5 attempts
  from this address this minute (with `/login` and `/signup`), or 10 wrong
  passwords on this session (`reauth_failed` in the activity).
- **401 `mfa_code_required`** on `/login`: the password was right and the account
  has a second factor: send the answer's `challenge` and a code to `/login/mfa`.
  **401 `mfa_challenge_expired`** there: the challenge is older than 5 minutes,
  used, or since then the password changed or the factor was removed or
  replaced: log in again.
- **401 or 403 `invalid_mfa_code`** on `/login/mfa` or `/reauth`: not a code the account's second factor
  accepts now, or one used already (a code works once, a recovery code too). Check
  the phone's clock: a code more than 30 s early or late is refused. Each is an
  `mfa_code_failed` in `GET /me/activity`, and ten in an hour answer 429.
- **403 `reauth_required`**: the action needs a password typed in the last 5
  minutes, and the token came from a refresh, or from a login or a `/reauth`
  longer ago; or, with a second factor set up, no code was typed for this token in
  those 5 minutes.
  `POST /reauth` with the password (and `code`), then send it again with the new
  token.
- **403 `mfa_required`** or **`mfa_enrollment_required`** inside an organization:
  you are its owner or an admin, and this session has not proven your second
  factor (`mfa_required`: `POST /reauth` with the password and a code, then send it
  again with the new token), or you have none (`mfa_enrollment_required`:
  `POST /me/mfa`, then `POST /me/mfa/confirm` with the app's code; that token then
  acts). A token from a refresh keeps its session's proof.
- **403 `role_not_allowed`** on a monitor you can read: your roles do not allow
  this change on it. `GET /t/<slug>/` gives your organization role and, under
  `teams`, your role in each team you are in; the monitor's `team` is its team; a
  monitor with `"team": null` is changed by the owner and admins only (_Roles_).
  Creating and deleting teams, moving monitors and making leads are the owner's
  and admins'; renaming a team and putting members in it or taking them out, its
  lead's too; leaving a team, anyone's (_Teams_). On the
  member list, invites, promoting or demoting: those are the owner's and admins',
  inviting an admin and promoting or demoting the owner's alone (_People_).
- **`password authentication failed for user`**: Postgres only applies `POSTGRES_PASSWORD`
  when its data volume is first created. If you changed the password in `.env` later,
  reset the database with `docker compose down -v` (deletes all data), then
  `make up`, which migrates first and then starts the stack.

## Releases

A release is a version tag on `main`. Pushing the tag runs
`.github/workflows/release.yml`, one job after the other
([ADR 0053](docs/adr/0053-deployment-artefact.md)):

| Job | Does |
| --- | --- |
| `version` | checks that the tag is the API version the docs show; nothing is pushed when it fails |
| `build` | builds the two images, `pulse` (api, worker, deliveries, scheduler and beat) and `pulse-backup` (the backup service), and pushes each to GitHub's registry by its digest only, with no tag |
| `ci` | every check of a pull request (_Continuous integration_), on the tagged commit, with those two images pulled by digest instead of built: the bytes tested are the bytes that ship |
| `promote` | adds the tags `<tag>` and `latest` (not on a pre-release) to the same two digests, `ghcr.io/wbaghdadi20/pulse` and `ghcr.io/wbaghdadi20/pulse-backup`, reads each tag back, and lists the digests in the run's summary under _Images_ |

A failed check leaves the candidates untagged in the registry, where nothing pulls
them; they are deleted by hand (the package's page on GitHub, _Package settings_).
Started by hand on `main` (_Actions_ tab, _Release_, _Run workflow_), the workflow
is a rehearsal: `build` and `ci` run, the tag check and `promote` do not, and
nothing is tagged. Started on another branch, it builds nothing. A tag builds
the commit it names: from this release on, `version` refuses a commit that `main`
does not contain. That catches a mistaken tag, not someone with write access, who
can edit the check out on a branch or tag an older commit without it. Only tag a
commit on `main` (_Cutting one_); who may push tags is who may publish.

Release runs never overlap: a run waits for the one before it. GitHub keeps one
waiting run at most, so a third run started meanwhile cancels the waiting one;
nothing of a cancelled run is tagged, and it is started again from its page (_Re-run
all jobs_).

Each published image carries an SPDX SBOM (every package in it, with its version)
and SLSA provenance (the commit, the Dockerfile and the workflow that built it),
stored next to it in the registry; they are not signed
([ADR 0043](docs/adr/0043-supply-chain-checks.md)). To read them, from any shell
with Docker:

```bash
docker buildx imagetools inspect ghcr.io/wbaghdadi20/pulse:v0.2.0 --format '{{ json .SBOM }}'
docker buildx imagetools inspect ghcr.io/wbaghdadi20/pulse:v0.2.0 --format '{{ json .Provenance }}'
```

The same works for `ghcr.io/wbaghdadi20/pulse-backup`, from v0.3.0 on.

Both packages are public, as the repository is: reading and pulling them needs
no login (checked with an empty Docker configuration on 2026-12-15). `pulse-backup`
was created public by the release rehearsal that day. `imagetools inspect` reads
the image's index from the registry without pulling it; `--format` picks one part
of it, printed as JSON: `.SBOM` gives `{"SPDX": {...}}`, whose `packages` list
holds Django and every other package, and `.Provenance` gives `{"SLSA": {...}}`,
whose `buildDefinition` names the Dockerfile and the git commit. The registry also
lists an `unknown/unknown` platform per tag: that entry holds these two documents,
and `docker pull` ignores it.

### When to release

- A MINOR release when a milestone delivers something people can use.
- Fixes in a release of their own, numbered as _Which number_ says; a security fix
  as soon as it is merged.
- A release candidate first (`v0.3.0-rc.1`, `-rc.2` if it needs another) when the
  release has a planned stop or a risky migration. It goes to a host of its own
  restored from a production backup ([docs/RESTORE.md](docs/RESTORE.md)), or through
  `.github/compat_drill.sh` (_Continuous integration_), never to production:
  production goes from the previous release straight to the final one. That host
  has its own `.env`, with its own `PULSE_SECRETS_KEY` and no mail relay, never
  production's: it holds copies of production's monitors and destinations, checks
  the same URLs, and its alerts would look like production's. With its own key
  the restored destinations cannot be opened, so nothing reaches production's
  receivers (docs/RESTORE.md, step 4 of H, lists every way out).
- 1.0.0 when Pulse is released to its users or handed over (_Which number_).

Every release is cut from `main` once `ci` and `compat` are green on it, and has
its notes (_Cutting one_, step 4).

### Cutting one

CI's `compat` job has compared every pull request with the last release: its API
(oasdiff), its migrations, and its images running on the new schema (_Continuous
integration_). A release whose API breaks needs the number _Which number_ gives.

1. On a branch, set the version in `config/settings.py`, without the `v`:
   `SPECTACULAR_SETTINGS["VERSION"] = "0.2.0"` (a pre-release too:
   `"0.2.0-rc.1"`). In `orgs/releases.py`, set `PREVIOUS_RELEASE` to the release
   this one follows, the last one not withdrawn, without the `v`
   (`PREVIOUS_RELEASE = "0.1.0"` for v0.2.0): `migrate_all` refuses a database
   that never ran it, and the `compat` job fails a version bump that names
   another. Then write the schema again, which puts the version in
   `info.version`:

   ```bash
   make openapi
   make release-check TAG=v0.2.0
   ```

   `make release-check` runs the release workflow's check early
   (`.github/release_version.py`, in the `api` container): it prints
   `v0.2.0 is the API version in docs/openapi.yaml.` Commit the three files and
   open a pull request. Undo: close the pull request.
2. After it is merged, tag `main` and push the tag:

   ```bash
   git switch main && git pull
   git tag -a v0.2.0 -m "v0.2.0"
   git push origin v0.2.0
   ```

   `git tag -a` makes an annotated tag (`-m` is its message), and pushing it
   starts the release. Undo, only if the release failed before publishing:
   `git push origin --delete v0.2.0 && git tag --delete v0.2.0`. "Before
   publishing" means before the job `promote` ran: until then no tag names the
   images.
3. If the job `version` fails with `The tag v0.2.0 is not v0.1.0, ...`, step 1
   was skipped. Nothing was pushed, because `build` waits for it: delete
   the tag (undo of step 2), do step 1, then step 2 again. If `ci` fails,
   nothing was tagged: fix the cause in a pull request, delete the tag, and tag
   the new `main`. If only `promote` failed (the registry, a token), run that job
   again from the run's page (_Re-run failed jobs_): it tags the digests `ci`
   tested, and tagging them twice gives the same result.
4. Publish its notes. The release workflow publishes the image but makes no
   release page on GitHub: this step makes it. In the checkout, on your machine,
   copy the template outside the checkout, fill it in by its comments (and delete
   them), then publish it:

   ```bash
   cp .github/release-notes-template.md /tmp/notes-v0.2.0.md
   gh run list --workflow release.yml --branch v0.2.0 --limit 1
   gh release create v0.2.0 --verify-tag --title v0.2.0 --notes-file /tmp/notes-v0.2.0.md
   ```

   `gh run list` prints the release run of the tag (`--branch` takes a tag too);
   on its page on GitHub, the summary's _Images_ table holds the two digests
   `promote` tagged: copy it into the notes' _Images_ section, which every host
   compares with what it runs (_Running one_). Notes without both digests are not
   published: a release whose `promote` did not finish is not one to install.
   `--verify-tag` stops if the tag is not on GitHub, `--title` names the page and
   `--notes-file` is its text. A pre-release adds `--prerelease`, so the page is
   never shown as the latest release. Undo: `gh release delete v0.2.0 --yes`,
   which deletes the page and keeps the tag and the image.
   Every statement in the notes is checked against the code at the tag; links go to
   README sections at the tag (`https://github.com/wbaghdadi20/pulse/blob/v0.2.0/README.md#<section>`);
   a guarantee is in precise words (what is automated and what is not, what was
   tested, what can be undone); the tone is factual. Data loss, a planned stop and
   anything clients must do come first; the _Deprecated_ section is always there.

Tag `main`, after the pull request is merged. "Rebase and merge" gives the
commits new hashes, so a tag made on the branch names commits that never reach
`main`. Never move or reuse a tag: a published version would change under whoever
runs it. A bad release is followed by the next release, numbered as _Which number_
says.

### Which number

Versions are `MAJOR.MINOR.PATCH`
([semantic versioning](https://semver.org/)). Ask what someone running the
previous version has to do:

| They have to                                                            | Bump  | Examples                                                           |
| ----------------------------------------------------------------------- | ----- | ------------------------------------------------------------------ |
| nothing                                                                 | PATCH | a bug fix, a faster query, a dependency update                     |
| nothing, but there is something new to use                              | MINOR | a new endpoint, an optional field, a setting with a default        |
| change a client, their `.env`, their alert receiver, or reset their data | MAJOR | anything _API_, _Compatibility_ calls breaking, a new required variable, a changed alert payload |

Pulse stays below 1.0 until it is released to its users or handed over; 1.0.0
comes then. Until then, as semantic versioning allows for `0.` versions, a breaking
change bumps MINOR (0.3.0 after 0.2.x) instead of MAJOR; from 1.0.0 on, only MAJOR.
CI's `compat` job fails a breaking API change unless the version went up that way.
The number only signals a break: from the first client API key on, the deprecation
notice (_API_, _Compatibility_) holds whatever the version, below 1.0 too, and CI
fails a removal before its sunset at any number. A release that needs a planned
stop says so in its notes, whatever its number. A tag such as `v0.3.0-rc.1` is a
pre-release: it is published under its own name, `latest` does not move, and the
`compat` job never compares with it.

### Running one

Upgrading a host to a release: [docs/DEPLOY.md](docs/DEPLOY.md#running-one), _Running one_. A host's first deployment: [docs/DEPLOY.md](docs/DEPLOY.md#first-deployment).

### A planned stop

[docs/DEPLOY.md](docs/DEPLOY.md#a-planned-stop), _A planned stop_.

### Rolling back

[docs/DEPLOY.md](docs/DEPLOY.md#rolling-back), _Rolling back_.

Rolling back the release that brought soft-deleted monitors (`monitors.0027`):
the previous version lists a deleted monitor as live, shows a public one on the
status page and erases one it is asked to delete. It never claims one, since a
deleted monitor is never due, but a member can still check one now, open an
incident on it by hand or change its interval, which makes it due again. Such an
incident opens and its `opened` alert goes out; this release never evaluates a
deleted monitor, so once it runs again that incident stays open and gets no
closing alert ([ADR 0048](docs/adr/0048-soft-deleted-monitors.md)).
Unapplying `0027` is not part of a rollback: its way back refuses while a deleted
monitor shares its name with another, and the deleted one is renamed first.

Rolling back the release that brought deleted organizations (`orgs.0013`,
[ADR 0061](docs/adr/0061-deleted-organizations.md)): the previous version does
not know the columns, so it serves, checks and alerts for a deleted organization
as if it were active, and its owner cannot restore it there. The rows stay
deleted; once this release runs again, they are left out again. The same holds
while a release rolls: do not delete an organization until the new release
serves alone. Unapplying `0013` is not part of a rollback: its way back drops the
columns, and every deleted organization becomes active for good.

Rolling back the release that brought the purge of deleted destinations
(`notifications` 0007, [ADR 0059](docs/adr/0059-purge.md)): the previous version
purges no destination, and an emptied one stays as it is: past its `purge_after`,
it cannot be restored or seen there either, and a delivery to it is skipped.
Unapplying `notifications` 0007 is not part of a rollback: its way back refuses
while an emptied destination exists.

Rolling back the release that brought slug holds (`orgs` 0014, [ADR
0059](docs/adr/0059-purge.md), _Part 3_): the previous version does not read
`slug_held_until`, so it neither lists nor sets holds; the holds stay and count
again once this release runs. It does not check `public` for tenant tables at
start. Unapplying `orgs` 0014 is not part of a rollback: its way back refuses
while an organization has no slug or no creation time.

### First install, or upgrading from v0.1.0

[docs/DEPLOY.md](docs/DEPLOY.md#first-install-or-upgrading-from-v010), _First install, or upgrading from v0.1.0_.

Upgrading from v0.2.0:

- Alerts go to each organization's destinations, no longer to
  `PULSE_WEBHOOK_URL` ([ADR 0054](docs/adr/0054-delivery-per-destination.md)). Set
  nothing new: every delivery setting has a default. Keep `PULSE_WEBHOOK_URL` and
  `PULSE_WEBHOOK_SECRET` in `.env` until the next release, so the previous version
  still starts on a rollback. Remove `PULSE_WEBHOOK_TIMEOUT_S` and
  `PULSE_ALERT_MAX_ATTEMPTS` before upgrading ([DEPLOY.md](docs/DEPLOY.md#running-one),
  _Running one_, step 2): nothing reads them now, and each left in `.env` is a warning
  that fails `make deploy-check`. The previous version reads both with a default of
  5, so a rollback starts without them (add them back only if they held other
  values). After the
  upgrade, the owner or an admin of each organization creates its destinations
  (_Alert destinations_): until it has one, its alerts go nowhere. An alert the
  previous version made and had not sent yet goes to the destinations the
  organization has when the new version picks it up. An incident open across the
  upgrade gets no ending: its opening went to the old receiver, and no
  destination was told. Undo: the previous version, whose alerts go to
  `PULSE_WEBHOOK_URL` again; deliveries still pending wait until the next upgrade.
- While `PULSE_WEBHOOK_URL` is still in `.env`, every start and `make
  deploy-check` print the information `pulse.I001`: the setting sends nothing now,
  and alerts go to each organization's destinations. `make deploy-check` passes
  with it and ends `System check identified 1 issue (2 silenced).` It goes away
  once the line is removed, with the next release.

- Sign-up without an invitation is closed by default (`PULSE_SIGNUP`,
  _Configuration_). A `.env` without that line answers 403 `signup_closed` to every
  `POST /signup` without an invite's token; invitations, existing accounts and
  their organizations work as before. To keep public sign-up, add the line
  `PULSE_SIGNUP=open` to `.env` before starting the new version (it is read at
  start). To close it, leave it out and create each new organization with
  `make create-organization` (_Onboarding a customer organization_). Undo: change
  the line, then `make up`.
- A check reads at most 1 MiB of an answer, decompressed
  ([ADR 0010](docs/adr/0010-check-deadline.md)). A monitor with `assertions`
  whose body is longer fails with `assertion_failed`, and opens an incident as
  any failure does. A monitor without `assertions` on a
  page over 1 MiB is judged once its first MiB has come, so one that was a
  `timeout` because the whole page came too late can now pass.

## Development

Install the git hooks once after cloning (requires [pre-commit](https://pre-commit.com/)):

    pre-commit install

Run all checks manually with `pre-commit run --all-files`.
The hooks fix a missing final newline and trailing whitespace, check YAML files,
large files and private keys (pre-commit-hooks), validate the Dependabot file and
the workflows against their schemas (check-jsonschema), and run gitleaks on what is
staged, ruff and mypy (strict, with django-stubs). Run the type checker alone with `mypy`. pre-commit downloads Go to
build gitleaks the first time, which takes a minute; no Go install is needed.

`compose.override.yaml` is merged automatically by Docker Compose. It builds the
image's `dev` stage, mounts the code into the `api` container and runs Django's
`runserver`, which reloads on save. To run the image that is published instead,
with gunicorn:

    docker compose -f compose.yaml up --build -d --wait

Passing -f compose.yaml tells Compose to use only that file, so the override isn't merged in.

Every mail Pulse sends in development lands in Mailpit, at http://127.0.0.1:8025
(`.env.example` points `PULSE_EMAIL_HOST` at it). `make send-test-email
TO=alice@acme.test` puts one there. Tests send nothing over the network: Django
swaps the relay for its in-memory backend, and every test starts with mail off.

### The image

One `Dockerfile`, two images
([ADR 0019](docs/adr/0019-image-stages-and-requirements.md)):

| Target    | Contains                                                         | Built by                                  |
| --------- | ---------------------------------------------------------------- | ----------------------------------------- |
| `runtime` | the packages in `requirements.txt` and the nine app packages     | `compose.yaml`, CI, the release           |
| `dev`     | the same, plus `requirements-dev.txt` and the whole repository   | `compose.override.yaml`                   |

A `builder` stage installs the runtime packages into `/venv`; `runtime` copies
that one directory and the code onto a clean `python:3.14-slim`, then
`collectstatic` copies the files the docs pages load into `/static`, which
WhiteNoise serves at `/static/` (outside `/app`, which the development containers
mount over). Both run as the user `app`, not root (`docker compose exec api whoami`), and `api`, `worker`,
`deliveries`, `scheduler` and `beat` are the same image started with different commands.

Every base image is pinned by tag and digest
(`FROM python:3.14-slim@sha256:...`; the backup image's `golang` (which builds restic)
and `postgres:16`, compose's `postgres:16`, `redis:7`, `caddy` and `mailpit` the same
way), so CI and the release start from the
same bytes. The digest is the multi-platform one, so an arm64 machine builds too.
Dependabot opens a PR when it moves; to move it by hand, print the new one, on the
host:

```bash
docker buildx imagetools inspect python:3.14-slim
```

and copy the `Digest:` line's `sha256:...` (the index, the first one printed, not
a platform's) into every `FROM` that names the image, then build and test as for
any PR ([ADR 0043](docs/adr/0043-supply-chain-checks.md)).

When the stages were introduced (D9):

| `docker images`                         | On disk | Compressed |
| --------------------------------------- | ------- | ---------- |
| before: one stage, everything installed | 541 MB  | 106 MB     |
| `runtime`                               | 386 MB  | 73.8 MB    |
| `dev`                                   | 595 MB  | 121 MB     |

The saving is the test, type and lint tools (mypy alone is 61 MB) and the files
that are no longer copied. Every dependency installs as a ready-made wheel, so the
builder stage has no compiler to leave behind.

The API docs (2026-11-25) made `runtime` 427 MB on disk, from 389 MB just before
them (django-tenants and tenant-schemas-celery were added after D9), and `dev` 635 MB: drf-spectacular and its dependencies, and Swagger UI's and
ReDoc's files twice, once installed and once (11 MB) collected into `/static`.
Without ReDoc, its files are no longer collected: `runtime` is 420 MB with 6 MB in
`/static`. Compressed, `runtime` went from 73.6 MB to 81.7 MB
with ReDoc and 80.4 MB without, measured with:

```bash
docker build --tag pulse:runtime .
docker save pulse:runtime | gzip -1 | wc -c
```

The first builds the `runtime` stage (the last one, so no `--target`) and names it
`pulse:runtime`. `docker save` writes that image as one archive to its output,
`gzip -1` compresses it quickly (as a registry roughly does), and `wc -c` counts
the bytes. Measured again on 2026-12-17 (`main` at `ee09a7a7`), the same way:
`runtime` is 434 MB on disk and 95.4 MB compressed.

A new dependency goes into one of two files, each pinned:

```bash
pip install <package>
pip freeze            # copy the new lines into the file they belong to
```

`requirements.txt` if the app imports it, `requirements-dev.txt` (which starts
with `-r requirements.txt`) if only tests or tools do. The tests cannot notice a
package on the wrong side, because they run with both installed; CI's last steps
run the built image for that reason. CI also audits both files for known
vulnerabilities (pip-audit), so a new pin with an advisory fails its own PR.

### Continuous integration

`.github/workflows/ci.yml` runs on every pull request and every push to `main`,
every Monday at 05:23 UTC on `main`, and on demand (_Actions_ tab, _CI_, _Run
workflow_): new advisories arrive against pins that did not change
([ADR 0020](docs/adr/0020-ci-and-releases.md),
[ADR 0043](docs/adr/0043-supply-chain-checks.md)). GitHub e-mails a scheduled
run's failure to whoever last changed its `cron` line.
Five jobs run side by side: `ci`, `compose`, `compat`, `catcher` and `backup`. On the
weekly schedule and on demand, two more scan the newest release's images
(`released-images-list`, then `released-images`, below).
The job `ci`, in this order, stopping at the first failure:

| Step                         | Runs                                                                 |
| ---------------------------- | -------------------------------------------------------------------- |
| Secrets (gitleaks)           | downloads gitleaks 8.30.1, checks its sha256 against the value in the workflow, then `gitleaks git --config .gitleaks.toml --redact --exit-code 1 --log-opts=HEAD .` on every commit (the checkout has `fetch-depth: 0`). `.gitleaks.toml` adds a rule for Pulse API keys to gitleaks' own and allows only the example key of the API docs, the production template's empty `PULSE_JWT_SECRET=` and the placeholder `PULSE_SECRETS_KEY` values of the templates and tests. |
| Secrets key                  | a `PULSE_SECRETS_KEY` made for this run: a key published in the repository fails the start checks with `DJANGO_DEBUG` off (`pulse.E033`) |
| Known vulnerabilities in the packages (pip-audit) | `pip-audit --strict --no-deps --disable-pip --progress-spinner off -r requirements.txt -r requirements-dev.txt`: fails on any known vulnerability in a pinned package. Both files by name: with `--disable-pip` the `-r` inside `requirements-dev.txt` is not followed |
| Lint (ruff)                  | `ruff check .` and `ruff format --check .`                           |
| Tenant boundaries (script)   | `python .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py`: fails on a foreign key across schemas, or a schema switch outside `orgs/tenancy.py` and `orgs/middleware.py` (tests and migrations included) without `# noqa: TID251` on one of its lines; prints SQL built in Python for review |
| Migration rules (script)     | `python .claude/skills/pulse-data/scripts/check-migrations.py --all`: every migration of the root apps; the two released before their rule print as `known` |
| Types (mypy)                 | `mypy`                                                               |
| Migrations match the models  | `manage.py makemigrations --check --dry-run`                         |
| API schema is current        | `manage.py spectacular --validate --fail-on-warn` into a temporary file, then `diff -u` with `docs/openapi.yaml`. Fails on a warning, an invalid schema or any difference: run `make openapi` and commit the file |
| Tests (pytest)               | `pytest -n auto --cov`, with `HYPOTHESIS_PROFILE=ci`                 |
| Image builds (docker build), or the release's (docker pull) | `docker build .`, or, in a release, `docker pull` of the candidate by digest |
| Image works (migrate, API, docs, worker) | `migrate_all`, start the API and a worker from that image, `/ready`, create an organization with `create_organization` and sign up with its owner invitation, log in, list its monitors, fetch `/schema`, `/docs` and a Swagger UI file under `/static/`, check that ReDoc's bundle is not served, ping the worker |
| A task sent from the command line runs (celery call) | `celery -A config call monitors.tasks.roll_up_checks` from a new container of the image, then wait up to 30 s for the worker's `rolled up` line with the printed task id |
| Image refuses a bad setting (API, worker, beat) | the image's `CMD`, `celery -A config --quiet worker` and `celery -A config --quiet beat --schedule /tmp/celerybeat-schedule`, each with `PULSE_FAIL_THRESHOLD=8` and no network: each must exit non-zero with the `(pulse.E014)` line |
| Image has no fixable high or critical vulnerability (grype) | `anchore/scan-action` runs Grype on `pulse:ci` with `.grype.yaml`: fails on a High or Critical that has a fix, printing the table. Last, so a new advisory does not hide whether the image works |
| Container logs               | always, even after a failure: the logs of the API and worker containers above |

Called by the release workflow, `ci.yml` is given the two candidate images as
inputs (`image` and `backup_image`, each `name@sha256:<digest>`). Then the jobs
`ci`, `compose`, `compat` and `backup` log in to ghcr.io and pull those instead of
building, under the same local names, so every later step, the Grype scans
included, runs on the bytes `promote` will tag. A reference that is not by digest
fails the step. Without inputs (pull requests, `main`, the schedule) each job
builds its own.

Postgres and Redis run as service containers. The steps run on the runner itself,
where those are on `localhost` and not under their Compose names; the workflow sets
`POSTGRES_HOST`, `CELERY_BROKER_URL` and `PULSE_REDIS_URL` accordingly. The job
`catcher` runs the catcher's tests, and `backup` the backup service's, in its own
image against a Postgres service container, restic's `rest-server` in append-only
mode and an SFTP server started in the job (the off-site copy's tests), then scans
that image as above. On the schedule and on demand, `released-images-list` lists the
newest release's images (`pulse` and `pulse-backup` of that tag, and the pinned
images of `compose.yaml` outside the `demo` profile), and `released-images` pulls
each and runs the same Grype scan on it: a new advisory against what hosts run
fails there. When the audit or a scan fails: DEBUGGING.md, _When a supply-chain
check fails_.

The job `compose` runs the production stack as a host does
([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md)):
`docker compose -f compose.yaml -f compose.release.yaml` with an `.env` made from
`.env.production.example` and secrets generated for the run, never printed. The
`.env` also starts the `proxy` profile, with Caddy's own certificate authority
(`PULSE_PROXY_TLS=internal`) on two free ports. It sets `PULSE_REGISTRY=localhost`
and `PULSE_VERSION=ci`, so the overlay runs the
images built in the job as `localhost/pulse:ci` and `localhost/pulse-backup:ci`, a registry
nothing can pull from, so a missing image fails instead of coming from Docker Hub.

| Step | Checks |
| --- | --- |
| A production .env from the template | the `.env` above, from `.env.production.example` |
| Images, as the release overlay names them | `docker build` of `.` and `backup/`, tagged as above, or, in a release, the candidates pulled by digest |
| Only Pulse's services, and the proxy | the template starts `api backup beat deliveries postgres proxy redis scheduler worker`, no `catcher` or `flaky` |
| Migrates | `run --rm api python manage.py migrate_all`, as `make up` does first |
| Starts healthy | `up -d --wait --wait-timeout 300`: nothing is built by Compose, as on a host |
| Deploy checks | `manage.py check --deploy --fail-level WARNING` in `api` |
| HTTPS behind the proxy | with `Host` and `X-Forwarded-Proto` sent by hand: plain HTTP answers `301` to `https://`, HTTPS answers carry `Strict-Transport-Security: max-age=31536000`, `/health` and `/ready` answer 200 over HTTP |
| HTTPS through the proxy | through Caddy with its root trusted: plain HTTP answers `308` to `https://`, HTTPS carries `Strict-Transport-Security`, and six logins from six forged `X-Forwarded-For` addresses get five 401s and a 429: the limit counts the real address |
| Memory limits and the worker's concurrency | every service but `postgres` has a memory limit, `worker` runs `--concurrency 4`, and each service is on its networks only (`api` on `default` and `edge`, `proxy` on `edge`) |
| The tick runs in the scheduler | the `queued N checks` line of a tick is in `scheduler`'s log, never in `worker`'s |
| A stopped process comes back | `kill -TERM 1` in `worker`, `deliveries`, `scheduler`, `beat`, then `api`: each is started again and healthy |
| Redis keeps its data | a key survives `kill redis`, then `down` and `up` |
| Container logs | always, even after a failure: every service's log |


The job `compat` compares the commit with the last release
([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)): the newest tag
`vX.Y.Z` the commit contains, other than its own, from `v0.2.0` on (v0.1.0 has no
organizations), leaving out the tags in `.github/withdrawn_releases.txt` (releases
rolled back: _Releases_, _Rolling back_). Until such a tag exists, it says
`No release since v0.2.0 to stay compatible with: nothing to compare.` and skips the
rest:

| Step | Runs |
| --- | --- |
| The last release (baseline) | `python .github/compat_baseline.py`: the tag, and whether the version allows a breaking change (a new minor below 1.0, a new major from 1.0) |
| API changes break no client (oasdiff) | `oasdiff breaking` (a pinned version, checked against its SHA-256) between the tag's `docs/openapi.yaml` and the commit's, with `--deprecation-days-stable 90`: fails on an error-level change, such as a removed field, unless the version allows it. Then `.github/compat_removals.py`, whatever the version: fails an operation removed without a `deprecated` notice and an `x-sunset` that has passed (a path parameter renamed is the same operation) |
| New migrations keep the previous release working (script) | `check-migrations.py --since <tag>`: in each migration the tag lacks, a drop, a rename, a removed `uq_` constraint or a `NOT NULL` column without a database default fails unless marked `# contract:` |
| Release drill | `.github/compat_drill.sh`: the tag's image from ghcr.io (the job may read packages) seeds an empty database and runs; this commit's `migrate_all` runs under it; the old code answers again; this commit's image replaces it; then the tag's image again, whose `migrate_all` must apply nothing. Each phase ends with `.github/compat_smoke.py` (sign up, through `create_organization` and the owner invitation where sign-up answers 403 `signup_closed`, log in, with a second factor where the release has them, teams, monitors, check now, uptime, status page, a scheduled check, and, where the release has destinations, an incident's alert received by the drill's catcher, signed with its destination's secret). A migration in `PLANNED_STOPS` skips the old-code phases and adds a warning |

To run the drill on a machine, build both images, write an env file whose database
is empty, and run
`.github/compat_drill.sh <previous image> <new image> <env file>`, with ports 8000
(Pulse) and 8001 (the drill's catcher) free, and in the env file
`PULSE_ALLOWED_PRIVATE_HOSTS=localhost` and
`PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS=127.0.0.1`. Where the host's network does
not reach the host's own ports (Docker Desktop), set `COMPAT_NETWORK` to a Docker
network that has the Postgres and Redis, with `PULSE_ALLOWED_PRIVATE_HOSTS=api` and
`PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS=catcher` in the env file (the script's
header says more).

To run the job against another baseline, a tag or any commit, start the workflow
by hand on a branch: on GitHub, _Actions_, _CI_, _Run workflow_, the branch, and
the tag or commit in `baseline`. Only `compat` uses it; a commit has no published
image, so the job builds one from its source. Nothing to undo.

GitHub enforces no check: `main` has no branch protection or ruleset that
requires one. A pull
request is merged only when `ci` and `compat` are green on its head, by the project's rule
([AGENTS.md](AGENTS.md), _Git and pull requests_), and nothing stops a merge that breaks it.

`.github/workflows/jira.yml` fails a pull request whose description names no Jira
issue (`BGERP-<number>`), unless it has the label `no-jira` (dependency bumps, pure
chores). Like `ci`, its check `jira` is not enforced by GitHub. A pull request opened in
the browser starts from `.github/pull_request_template.md`, which begins with that link.

Every action in the workflows is pinned by commit, with its version in a comment
(`actions/checkout@<40 hex> # v7.0.1`); `tests/test_supply_chain.py` fails on any
other form. Dependabot (`.github/dependabot.yml`) opens PRs, labelled `no-jira`,
for new versions of the Python packages (weekly, minor and patch together), the
base images (daily, one PR per image across every Dockerfile), the compose images
and the actions (weekly). Updates that are not security fixes wait 7 days. It
never offers Python 3.15 or a new Postgres or Redis major (each a deliberate move:
CI and the type checker, the data directory, Redis 8's licence), nor a new
`python-dateutil` major, nor `ruff`, whose
pin must equal the pre-commit hook's rev: bump both by hand. Its PRs carry its own
description, not the template, and are merged like any other once `ci` and `compat` are green.

To reproduce a CI failure, read the failing step's log in the pull request's
_Checks_ tab. When it passes locally and fails there, the difference is nearly
always an environment variable or a host name.

### Tests

```bash
docker compose exec api pytest            # run everything
docker compose exec api pytest -n auto    # the same on every core, one test database per worker
docker compose exec api pytest --cov      # with a coverage report
docker compose exec api pytest --create-db  # after a new migration (tests reuse the DB otherwise)
docker compose exec api pytest tests/monitors/test_incidents.py -v  # one file
docker compose exec api pytest -m "not django_db"  # only the pure tests, no database (~0.05 s)
docker compose exec api pytest tests/monitors/test_incidents_properties.py --hypothesis-show-statistics  # how often each branch ran
docker compose exec api env HYPOTHESIS_PROFILE=ci pytest   # 2000 examples per property instead of 500
docker compose run --rm catcher pytest -q  # the catcher's own tests (signature verification)
docker compose run --rm backup python3 -m pytest -q  # the backup service's, against the postgres service
```

Tests live in a root-level `tests/` package, one sub-package per Django app
(`tests/accounts/`, `tests/apikeys/`, `tests/audit/`, `tests/config/`,
`tests/core/`, `tests/monitors/`, `tests/notifications/`, `tests/orgs/`,
`tests/teams/`), and the project's own files (the compose files, the workflows,
the Makefile, the release scripts) tested at the top of `tests/`, with the
shared fixtures in `tests/conftest.py` so every app can use them: `api` (a client
logged in as `user`, with the token of a session opened directly instead of through
`/login`; `token_for(user)` gives one),
`anon` (no token), `monitor`, `fake_check`, and `dns`, which replaces the resolver
for every test so none looks a name up for real.

Every test database holds the template schema and two organizations, `acme` and
`globex`, created once. Their schemas are named after their ids, which depend on the
database: a test reads them with `schema_of("acme")` or `acme.schema_name`, never
a literal. A test that uses the database runs inside `acme`'s schema,
`user` is its owner, and the clients send any path the public URLs do not know to
`/t/acme/...`. `with globex:` runs a block in the other one. A test of the tick,
the roll-up or `migrate_all` is marked `starts_in_public`, as a worker and
`manage.py` start there. `published` records every task message as it would reach
the broker, its schema header included, and `as_the_worker` runs one message the
way the worker does. A test that needs its
rows committed (a second connection must see them) uses the `committed` fixture
instead of `transaction=True`, whose cleanup would empty the shared tables. It
empties acme's tables before and after, deletes any row the test left in a table
of `public` (the apps in `SHARED_APPS`) and fails it, fails it too if a row there
was removed, and refuses any
database whose name does not start with `test_`, even when it is the only test
selected. Keeping tests out of
the app packages also keeps them out of the coverage report's `source`.

Locally, tests run inside the `api` container because they need the same
environment and database host as the app. CI runs the same suite on its runner,
with Postgres and Redis on `localhost` (see _Continuous integration_). `pytest-django` creates a separate `test_pulse` database
and wraps each test in a transaction that is rolled back, so tests never touch
development data and always start empty.

The suite is safe to run in parallel (`-n auto`, pytest-xdist). Each worker
process gets its own Postgres database from pytest-django (`test_pulse_gw0`,
`test_pulse_gw1`, ...) and its own in-process cache. The Redis tests share one
Redis database, so the `redis_db` fixture holds a file lock for the length of a
test and the workers take turns. After a new migration, pass `--create-db` once.
With `-n auto` on 16 cores, the 5,573 tests took 110 s, their databases created
again (`--create-db`), measured on 2026-12-17.

The kinds of tests, fastest first:

| Where                                                                | What                                                                        | Needs             |
| -------------------------------------------------------------------- | --------------------------------------------------------------------------- | ----------------- |
| `tests/monitors/test_incidents.py`, `test_verdict.py`, `test_validators.py` | pure logic: the state machine, the verdict as a table                | nothing           |
| `tests/monitors/test_incidents_properties.py`                        | Hypothesis: random up/down sequences through `decide()`, four invariants    | nothing           |
| `tests/monitors/test_checks.py`                                      | `probe()` against `httpx.MockTransport`: every `error_type`, no network     | nothing           |
| `tests/core/test_outbound.py`, `tests/notifications/test_receiver_answers.py` | the outbound client, and the webhook, Slack and mail sends, against a loopback server (`tests/loopback.py`) that counts connections | nothing        |
| `tests/monitors/test_api.py`, `test_incident_flow.py`, `test_status_page.py`, `tests/core/` | the full stack through DRF's `APIClient`             | the test database |
| `tests/monitors/test_claim.py`                                       | claiming due monitors, including a second connection that must not wait      | the test database |
| `tests/monitors/test_locks.py`, `test_tasks.py`                      | the check lock against a real Redis (database 15, emptied around each test)  | Redis             |

Two things are injectable so tests can control them: `probe(monitor, client=...)`
takes an httpx client (tests pass a fake transport; production passes nothing and
gets the process's shared client from `core/outbound.py`), and
`get_uptime(..., now=...)` takes the current time. The database tests are the ones marked `django_db`, so
`-m "not django_db"` is the unit/integration switch: no extra markers to maintain.
Coverage is configured in `pyproject.toml`. Its `source` is `accounts`, `core`,
`monitors`, `orgs` and `teams`, so the figure CI prints leaves out `apikeys`,
`audit` and `notifications`, which the tests run all the same.

### Mutation testing

Coverage says a line ran; it doesn't say a test would notice if the line were
wrong. [mutmut](https://mutmut.readthedocs.io/) changes the code on purpose
(`<` to `<=`, a constant to `None`, an argument dropped) and runs the tests against
each mutant. A mutant the tests don't kill is a gap, or an *equivalent mutant*
(no observable change, e.g. `is` to `==` on booleans) that no test can kill.

```bash
docker compose exec api mutmut run        # a few minutes; results persist in mutants/
docker compose exec api mutmut results    # the survivors
docker compose exec api mutmut show <id>  # the diff of one mutant
```

Configuration is in `pyproject.toml`. `monitors/incidents.py` on its own had **27
mutants, 0 survivors**, so the scope became the whole `monitors/` and `core/`
source, and later `accounts/` (migrations, management commands, models, admin and
apps excluded). The scores below were measured on D5, D6 and D9, and not since:

| Run                                   | Mutants | Survived | Killed |
| ------------------------------------- | ------- | -------- | ------ |
| baseline                              | 392     | 63       | 84%    |
| after 7 new tests                     | 392     | 45       | 89%    |
| after the JSON-assertion feature too  | 436     | 54       | 88%    |
| D6: Celery tasks and alerts added     | 547     | 76       | 86%    |
| D6: after pinning the alert payload   | 547     | 63       | 88%    |
| D9: everything since, `accounts/` too | 1447    | 120      | 92%    |

The 13 D6 survivors killed by one test were the alert payload keys and the
`Content-Type` header: the webhook contract was sent but never asserted. The 8 that
remained in `alerting.deliver` (since replaced by `notifications/`) were equivalent mutants (`sort_keys`, the JSON separators,
`refresh_from_db` field list): they change bytes that are signed and verified
consistently either way, so no behaviour a test could observe. `send_alert` itself had
no survivors.

The 18 killed survivors were real gaps, each now a test: the uptime and incident
queries were never checked to filter by monitor (`test_uptime_counts_only_this_monitors_checks`,
`test_incidents_are_per_monitor`), the probe's no-client branch and the timeout
it sends were untested, latency was never asserted to be in milliseconds, the 409
messages and the incident `cause` were never read, and `PATCH` with invalid input
had no test. Most of what survives is error-message wording, `output_field` on an
aggregate Django infers anyway, and `update_fields` lists: equivalent or not worth
a test. The remaining ones to look at are in `validate_assertions`.

mutmut runs the tests from a copy in `mutants/`, which is why `pyproject.toml` pins
pytest's import path to the rootdir (`pythonpath`, `django_find_project = false`):
without that, pytest-django puts the real package first on `sys.path` and every
mutant silently "survives" untested. See DEBUGGING.md, bug 3.
