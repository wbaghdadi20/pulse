# Pulse

Pulse is an uptime monitor and status page. It checks HTTP services on a schedule,
records every result, opens and resolves incidents, sends alerts to each
organization's webhooks (signed), Slack channels and mailboxes, and serves a public
status page. Each customer is an organization with its own
Postgres schema, and its API is under `/t/<slug>/`.

Built with Django, PostgreSQL, Celery, Redis and Docker Compose.

It is made for one installation, run by an operator for its customers. Each
customer is an organization, with its people, roles and teams inside it. Sign-up
is closed by default (`PULSE_SIGNUP`): the operator creates each organization, and
people join through an invitation. Pulse watches services and tells people when
they fail; it is not a paging or on-call tool, nor an observability platform. What
it does not do, and why: [ARCHITECTURE.md, _Known limits_](ARCHITECTURE.md#known-limits).

## What a release is

A release is a version tag on `main`, such as `v0.2.0`, and the container images
published with it on GitHub's registry. These are what the repository's
_Packages_ list. They are Docker images, not Python packages:

| Image | What it runs | Built from |
| --- | --- | --- |
| `ghcr.io/<owner>/pulse` | Pulse itself: `api`, `worker`, `deliveries`, `scheduler` and `beat`, one image started with five commands | `Dockerfile`, its `runtime` stage |
| `ghcr.io/<owner>/pulse-backup` | the `backup` service: Postgres 16's `pg_dump` and restic, which dump Pulse's database and copy the dumps off-site. It is not a backup of Pulse and holds no Pulse code | `backup/Dockerfile` |

Both carry the release's tag, the same version as `docs/openapi.yaml`'s
`info.version`; `pulse-backup` is published from v0.3.0 on, and v0.2.0 shipped
`pulse` alone. `<owner>` here and below is the GitHub account the repository is
under; each release's page lists its images' full names. A host pulls them and builds nothing: it names its version in
`PULSE_VERSION`, and `compose.release.yaml` refuses to start without one; it runs
each image only by the digest the release published, checked before anything
starts ([docs/DEPLOY.md, _The two images_](docs/DEPLOY.md#the-two-images)). Development builds `pulse` from the checkout
instead (_Try it_). How a release is cut and tested: _Releases_, below.

## Prerequisites

- [Git](https://git-scm.com/)
- [Docker](https://docs.docker.com/get-docker/) Engine 25 or later with Docker Compose v2 (`docker version`,
  `docker compose version`). Older engines ignore the health checks' `start_interval`, so `up --wait` takes longer.
  A production host needs Engine 28.3.3 or later: on older engines, other machines can reach the ports Pulse
  publishes on the host's loopback ([docs/DEPLOY.md, _TLS in front of Pulse_](docs/DEPLOY.md#tls-in-front-of-pulse)). Its Compose comes with the same Docker release or is
  newer: `compose.release.yaml` uses `!reset` and `!override` (tried on Compose 5.6.1 and CI's runner)
- Python 3, on the host: to generate the secret keys, to read the JSON answers in the examples, and for
  `make status`, `make demo-ready` and `make demo-alerts`. The app itself runs in Docker
- `make`, optional: shortcuts for the Compose commands ([docs/DEVELOPMENT.md, _Everyday commands_](docs/DEVELOPMENT.md#everyday-commands))

## Try it

On your own machine, in development: Compose builds Pulse from this checkout and
starts it with helpers that exist only in development: `shop` and `flaky` to watch,
the alert inbox `catcher`, and Mailpit, which catches every mail. It needs the
_Prerequisites_ above, `make` included.

1. Get the code and make your `.env`:

   ```bash
   git clone https://github.com/<owner>/pulse.git
   cd pulse
   cp .env.example .env
   ```

   In `.env`, set `DJANGO_SECRET_KEY` and `PULSE_JWT_SECRET` to two different
   values, each printed by
   `python3 -c "import secrets; print(secrets.token_urlsafe(50))"`, and
   `POSTGRES_PASSWORD` to a password of your own.

2. Start Pulse, then fill it with two demo organizations, `acme` and `globex`, with
   their people, monitors and alert destinations:

   ```bash
   make up
   make seed
   ```

   `make up` builds the image, migrates the database, and returns once every
   service is healthy. `make seed` prints each demo account and its password.

3. Open acme's status page, which updates by itself:
   http://localhost:8100/t/acme/status/live.

4. Break something and watch the alerts. `make demo-break` stops `shop`'s Redis.
   In about a minute and a half the page shows `shop deep` as `down`, and the
   alerts arrive: the signed webhook and the Slack line in the catcher
   (http://localhost:8400), and the mail in Mailpit (http://127.0.0.1:8025).
   `make demo-fix` starts that Redis again. About half a minute later the incident
   resolves, and an alert says `shop deep` is up again:

   ```bash
   make demo-break
   make demo-fix
   ```

Undo: `make down` stops everything and keeps the data, and `docker compose down -v`
then deletes Pulse's database too. Next, the API by hand, from an organization of
your own to its first monitor: _Quick start_ below. Every development command and
target: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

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
| `mailpit`  | catches every mail Pulse sends ([docs/OPERATIONS.md, _Sending mail_](docs/OPERATIONS.md#sending-mail)); profile `demo`, development only | http://127.0.0.1:8025 (bound to 127.0.0.1 only); its SMTP port, 1025, not published |
| `backup`   | dumps the database at 02:00 UTC into the `backups` volume; unhealthy while dumps fail (_Backups_) | no port |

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

## Documentation

| You are | Read |
| --- | --- |
| using Pulse in an organization: people, teams, monitors, alerts, the status page | this README, from _API_ on; each endpoint at http://localhost:8100/docs |
| integrating with the API | `/docs` and [docs/openapi.yaml](docs/openapi.yaml); this README's _API_, _Compatibility_, _API keys_, _Which endpoints are idempotent_ and _Alerts_ |
| installing, upgrading or rolling back a host, its TLS proxy, what each image holds | [docs/DEPLOY.md](docs/DEPLOY.md) |
| running it day to day | [docs/OPERATIONS.md](docs/OPERATIONS.md) (the `make` targets, a new customer, people locked out, mail, retention and the purge, what is recorded, logs); [docs/CONFIGURATION.md](docs/CONFIGURATION.md); this README's _Backups_, _Health and readiness_ and _Troubleshooting_; [DEBUGGING.md](DEBUGGING.md) |
| bringing data back from a backup | [docs/RESTORE.md](docs/RESTORE.md) |
| learning how it is built and why | [ARCHITECTURE.md](ARCHITECTURE.md) (C4 diagrams, data model, request and task flows, the main decisions), [docs/adr/](docs/adr/), designs decided and not built yet in [docs/design/](docs/design/) |
| checking its security | [SECURITY.md](SECURITY.md): how it was attacked and fixed |
| sizing it | [LOADTEST.md](LOADTEST.md): how much load it takes and what limits it |
| changing the code | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), [AGENTS.md](AGENTS.md) |
| cutting a release | _Releases_ below |
| taking Pulse over | [docs/HANDOVER.md](docs/HANDOVER.md): what is handed over, and what is left for its operators to decide |

The sections after this one are still to be given files of their own
([ADR 0064](docs/adr/0064-documentation-by-audience.md)). Sections already moved
out are listed in _Moved sections_, at the end.

## Quick start

1. Clone the repo:

   ```bash
   git clone https://github.com/<owner>/pulse.git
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
   installation makes its own ([docs/CONFIGURATION.md, _The secrets key_](docs/CONFIGURATION.md#the-secrets-key)).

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
   watch. It is a separate Compose project (see [docs/DEVELOPMENT.md, _shop_](docs/DEVELOPMENT.md#shop-a-target-with-real-dependencies)):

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
   Sign-up without an invitation is closed (`PULSE_SIGNUP=closed`, [docs/CONFIGURATION.md](docs/CONFIGURATION.md)):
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
   `globex`, and prints how to log in as each ([docs/DEVELOPMENT.md, _Shortcuts_](docs/DEVELOPMENT.md#shortcuts)). Its owners and admins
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
   (_Alert destinations_, and [docs/DEVELOPMENT.md, _catcher: the alert inbox_](docs/DEVELOPMENT.md#catcher-the-alert-inbox) for one in development).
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
    `[Pulse] my-team: shop is up again`, says how long it lasted. Stopped again
    soon after, `shop` needs ten passing checks to be up again (_Incidents and
    flap protection_):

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
  invite, promoting or demoting one, removing a member, leaving as the only one,
  handing over ownership (_People_ below),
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
  count once ([docs/OPERATIONS.md, _Letting someone in during a password flood_](docs/OPERATIONS.md#letting-someone-in-during-a-password-flood)). The limit per address
  and the password check stay.
- **After a leaked `PULSE_JWT_SECRET`, or a suspected theft of tokens**: the steps
  are in [SECURITY.md](SECURITY.md), _8. Using a stolen token_ (`make end-sessions`).

**Resetting a forgotten password** (only while Pulse sends mail, [docs/OPERATIONS.md, _Sending mail_](docs/OPERATIONS.md#sending-mail);
otherwise both routes answer 404 and the operator's recovery proof is the way back,
[docs/OPERATIONS.md, _Letting someone in during a password flood_](docs/OPERATIONS.md#letting-someone-in-during-a-password-flood)). `POST /password-reset` with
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
  you, they reset it ([docs/OPERATIONS.md, _Resetting someone's second factor_](docs/OPERATIONS.md#resetting-someones-second-factor)): every session ends,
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
purged may be, once its hold of `PULSE_SLUG_REUSE_DAYS` is over ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)), and a script holding only the slug would then act
on the new one ([ADR 0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md)). Request bodies are JSON (`-H 'Content-Type: application/json'`);
a form, which is what `curl -d` sends without that header, answers 415.

With `DJANGO_DEBUG=true` (development), an unknown path, a refused request such as
a host not allowed, and an unhandled error answer Django's HTML debug pages
instead of JSON ([ADR 0002](docs/adr/0002-layering.md)).

### Compatibility

What a client may rely on, from one release to the next
([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)):

- **Every release before 1.0.0 is a beta.** It may break the API or the alert webhooks
  without the 90 days' notice below. A beta client still gets this: the break is marked,
  comes with a new version line, and the [upgrade notes](docs/upgrade/) say what the
  client has to do; and a sunset, once announced, is kept.
- **Within a version line, changes are additive**: new endpoints, new optional
  request fields, new fields in answers, new error answers for input that was not
  accepted before. A client ignores fields it does not know; Pulse ignores
  request fields it does not know. A field's name is its serializer's: renaming a
  column never renames a field (`source=`).
- **Breaking** means a new version line (_Releases_, _Which number_): an endpoint,
  a field or an enum value removed or renamed; a new required request field; a
  narrower range of accepted values; a changed type, status, error shape,
  authentication or order of answers; a change to an alert webhook's payload, headers or
  signature that breaks a receiver.
- **From 1.0.0 on, notice comes first**: at least 90 days and one release, for the API
  and the webhooks. Before 1.0.0 a deprecation may come first. A deprecated operation is
  marked `deprecated: true` in the schema, and every answer it gives below 400
  carries `Deprecation: @<Unix seconds of the day it was deprecated>`
  ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)) and
  `Link: <notice>; rel="deprecation"`. Once its removal is decided, from how much
  it is still used, it also carries `Sunset: <HTTP date of its removal>`
  ([RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)), and the schema
  `x-sunset`. An error answer carries none of them. It is removed at the earliest
  in the first release after its sunset, which is at least 90 days and one
  release after the release that deprecated it; a new version number never
  shortens that, and from 1.0.0 on none is removed without a sunset.
  A deprecated field is marked `deprecated: true` in the schema
  and named in the release notes; it gets no header, since the headers name an
  operation. A webhook's payload, headers and signature get the same notice from
  1.0.0 on, in the release notes only; before that, a change that breaks a receiver
  is marked as breaking and the [upgrade notes](docs/upgrade/) say what to do.

For a developer: `core.deprecation.deprecated(since=..., link=...)` on the view's
method, above or below its `extend_schema`, and `sunset=...` once removal is
decided (one under 90 days after `since` fails at import); for a field,
`extend_schema_serializer(deprecate_fields=[...])` on its serializer; for a request
parameter, `OpenApiParameter(deprecated=True)` or `deprecate_fields`, and
`core.deprecation.deprecated_parameters("<name>")` on the view's method; a line in
the upgrade notes' _Deprecated_ section either way (_Releases_, _When to release_);
then `make openapi`.

Each use is logged at INFO, `deprecated operation used` or
`deprecated parameter used`, with the route, the method, a person's membership
id or an API key's id and prefix (never the key), and the parameter; the
organization is on every line. Their count over a
release decides the sunset. A deprecated field in an answer cannot be counted: Pulse cannot tell whether a
client reads it.

CI compares `docs/openapi.yaml` with the last release's (`oasdiff breaking`) and
fails a breaking change unless its commit is marked breaking or the version went
up as _Which number_ says (both there); and it
fails an operation removed before its sunset, and a field's or parameter's sunset less
than 90 days ahead, whatever the version, and from 1.0.0 on an operation removed without
a sunset (`.github/compat_removals.py`). The webhook payload is not in the schema.

What holds each promise, and what that does not show:

| Promise | Held by | Not shown |
| --- | --- | --- |
| No break in the schema without a new version line | `oasdiff` in CI's `compat` job, against the last release's `docs/openapi.yaml`, with the rules of `.github/oasdiff.yaml`: it fails a removed path, field, parameter, enum value, status or answer header, a success status added to an operation, a changed type, a narrower range, a changed pattern, a new required field, an authentication scheme removed from a route or newly asked for, and a route made public. It also fails a limit raised on a field that answers have too (a longer name, for example), and a deprecation without a sunset, which the promise allows. `tests/test_compat_breaking.py` tries each kind in the same job | what it lets pass (tried with 1.41.0): an enum value added to an answer; a changed default; what is removed after its `x-sunset` has passed, except an answer's optional field, which fails. What the schema does not say: a field's meaning, the order of answers. A commit marked breaking lets any break through: the mark is a person's judgement |
| Answers are as the schema says | `test_real_answers_are_valid_against_the_schema` (`tests/core/test_openapi.py`) | answers it does not call: it has a list of them, not every one. A field the answer has and the schema does not name |
| Unknown request fields are ignored | `test_a_request_field_pulse_does_not_know_is_ignored` (`tests/orgs/test_every_route.py`), on every route that changes something and reads a body, with one body for each | an unknown field inside a nested object, or in another form of a route's body (signing up with an invitation, an email destination) |
| The order of answers | `tests/orgs/test_response_contract.py` | no comparison with the last release: a change to the order and to its test in one pull request is seen in review only |
| The deprecation headers, on answers below 400 only | `tests/core/test_deprecation.py` | that an operation meant to be deprecated was marked |
| No operation removed before its sunset; from 1.0.0 on, none without one | `.github/compat_removals.py` in the `compat` job (`tests/test_compat_removals.py`): a sunset the last release announced must have passed; from 1.0.0 on it must have announced one, before that a removal without one is a warning. A sunset under 90 days after `since` does not start (`test_a_notice_under_90_days_is_refused`) | `since` is a date someone types: that the release came out by then is not checked. For a field or a parameter, only its sunset is checked: 90 days ahead or more when it is first written or moved earlier (counted from the day CI runs, at the release too). One removed without notice, or before that sunset, by a commit marked breaking passes. An operation's sunset is compared with the last release's only when the operation goes: a beta that takes an announced sunset back, after which the next may remove the operation with a warning only, is seen in review only. Nothing checks the notice of a change to webhooks |
| The alert webhook payload | `test_the_payload_is_the_documented_contract` (`tests/monitors/test_alerts.py`) pins every key and value of one `incident.resolved` | no comparison with the last release: a pull request that changes the test with the payload is seen in review only |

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

Adding or changing an endpoint, and keeping `docs/openapi.yaml` current:
[docs/DEVELOPMENT.md, _Changing the API_](docs/DEVELOPMENT.md#changing-the-api).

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
kind to try ([docs/DEVELOPMENT.md, _Shortcuts_](docs/DEVELOPMENT.md#shortcuts)).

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
  joins, the others then answer 409, and stop working when that person leaves or is
  removed.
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
- **Removing someone.** `DELETE /t/<slug>/members/<id>/`, `<id>` from the member list,
  answers 204: a member by the owner and admins, an admin by the owner alone, with a
  recent password. Their next request to the organization is a 404; their account and
  their other organizations are untouched. The monitors they were the contact of are
  still checked, in the same teams, with no contact; their places in teams end; the
  pending invites they made, and those made to their email, stop working. **Two things
  to check**: API keys they made or were given keep working (`GET /t/<slug>/api-keys/`), and so does a
  pending invite to another address of theirs (`GET /t/<slug>/invites/`), since Pulse
  cannot tell that two addresses are one person. The owner is not removed: 409 until
  ownership is transferred. Oneself is a 400: one leaves instead.
- **Leaving.** `POST /t/<slug>/leave`, with no body, does the same to yourself and
  answers 204; no password is asked. The owner gets a 409 while anyone else is a
  member. Alone, the owner's leaving deletes the organization, with a recent password
  and as `DELETE /t/<slug>/` does: it can be restored until its `purge_after`.
- **Coming back.** Someone who left is invited again like anyone else, and gets a new
  membership with a new id, in no team and the contact of nothing.
- **Closing an account everywhere** is the operator's: `make deactivate-user`
  ([OPERATIONS.md](docs/OPERATIONS.md#shortcuts)). Nobody logs in to it
  again, and it leaves every organization as above
  ([ADR 0014](docs/adr/0014-ownership.md), amended 2026-12-26).

Each of these changes writes one log line (`invite_created`, `invite_revoked`,
`invite_resent`, `invite_accepted`, `member_role_changed`, `ownership_transferred` with the number
of invites it revoked, `member_removed`, `member_left`, `member_deactivated` with the
ids of the monitors and teams they left) with who did it and where, never the token.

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
  "purge_after": "2027-01-16T09:00:00Z"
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
  `purge_after` is `deleted_at` plus `PULSE_GRACE_DAYS` days (default 30), on the
  database's clock, stored at the deletion: changing the setting later changes
  nothing already deleted. Past it, the night's purge removes it for good
  ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)).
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

No other member restores it. When its owner cannot (they left, or lost their
account), acksession's operator does, on a request checked outside Pulse, with
`make restore-organization`: the same restore, before the same `purge_after`
([docs/OPERATIONS.md, _Restoring an organization its owner cannot_](docs/OPERATIONS.md#restoring-an-organization-its-owner-cannot)).
Why, and the other choices: [ADR 0061](docs/adr/0061-deleted-organizations.md).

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
  ones, until 90 days after they ended ([docs/OPERATIONS.md, _Ended API keys_](docs/OPERATIONS.md#ended-api-keys)).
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

- **Nobody to tell.** While an organization has no active destination (none made, or
  all inactive or deleted), every incident that opens reaches nobody, and a
  destination made later is not told of it. Everyone in the organization sees it in
  `GET /t/<slug>/`: `"warnings": [{"code": "no_active_destination", "detail": ...}]`,
  `[]` otherwise. The operator lists such organizations, on the host, in the checkout
  Pulse runs from, with `make without-destination` (reads only), and each such opening
  is one WARNING, `alert_not_routed`, in the log (`notification_reached_nobody` when
  the last destination was switched off or deleted before the opening was sent)
  ([DEBUGGING.md, _An alert did not reach a destination_](DEBUGGING.md#an-alert-did-not-reach-a-destination)).
- **A recent password** is needed to make, restore or delete one, to give one a
  new `url` or `to`, and to switch an inactive one back on: your password typed in the last 5 minutes, or `403`
  `reauth_required`; then `POST /reauth` and send it again. A new or restored
  destination receives every alert, as a new URL does.
- **A webhook.** `POST /t/<slug>/destinations/` with
  `{"name": "On-call", "type": "webhook", "url": "https://hooks.example.com/T0/abc"}`.
  The answer (201) holds `secret`, `whsec_` and 44 characters, this once: the
  receiver checks each alert's signature with it. Afterwards the URL shows as
  `https://hooks.example.com/…`, so name two webhooks of one host apart; the full
  URL and the secret are kept encrypted ([docs/CONFIGURATION.md, _The secrets key_](docs/CONFIGURATION.md#the-secrets-key)).
- **A Slack channel.** `{"name": "#ops", "type": "slack", "url": "<the incoming webhook URL>"}`.
  In Slack: create an app at api.slack.com/apps, turn on **Incoming Webhooks**,
  press **Add New Webhook to Workspace**, pick the channel, and copy the URL
  (`https://hooks.slack.com/services/T…/B…/…`). It shows as
  `https://hooks.slack.com/services/T…/B…/…` without its last part, which is
  the credential.
- **A mailbox.** `{"name": "Ops mail", "type": "email", "to": "ops@acme.test"}`:
  one address, without a display name. Refused while mail is off ([docs/OPERATIONS.md, _Sending mail_](docs/OPERATIONS.md#sending-mail)).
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
  `inactive` skips what it was still to be sent; `active` again sends none of it,
  except a delivery that was `sending` at the switch-off, if it is on again before
  the worker has finished with it.
- **Deleting and restoring.** `DELETE /t/<slug>/destinations/<id>/`, with
  `?confirm=true` while it has open incidents (the same `409`); what it was still
  to be sent is skipped, and a restore brings none of it back. A deleted destination is listed at `GET /t/<slug>/destinations/deleted/`
  with its `purge_after`, 30 days later (`PULSE_GRACE_DAYS`), and
  `POST /t/<slug>/destinations/<id>/restore/` brings it back as it was until then;
  `409` when a live one took its name meanwhile. The night after `purge_after` the
  purge clears its deliveries' error text and shown targets, then deletes it, or,
  while a delivery still names it, removes its URL, secret and configuration from
  its row and keeps its name for the delivery log ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)). Its audit entries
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

What holds this (tests in `tests/notifications/`), and what that does not show. Whether
and when an alert arrives is _Sending to a destination_'s subject, not this table's:

| Promise | Held by | Not shown |
| --- | --- | --- |
| Owner and admins only; members and API keys refused | `test_a_member_hears_about_the_role_before_an_unknown_id_or_a_bad_body`, `test_an_admin_api_key_is_refused_every_route`, and for every read there is, a new one too, `test_a_member_and_an_api_key_are_refused_every_read_there_is` (`test_destinations.py`), `test_a_member_and_a_key_are_refused` (`test_ping.py`); a new route that changes something needs a case in `tests/orgs/test_route_actions.py` | - |
| A recent password for each change that names one above | the `..._needs_a_recent_password` tests of `test_destinations.py` | that a new route which should ask for one does |
| The secret is shown once; the URL's credential part never, in answers, logs or the audit log | `test_a_webhook_secret_is_answered_once_and_the_url_never_again`, `test_a_slack_url_shows_its_team_and_channel_never_its_token` (`test_destinations.py`), `test_no_log_line_or_answer_holds_the_url_or_its_secret` (`test_ping.py`) | what a proxy or the receiver logs |
| Only an address Pulse may call | `test_a_private_or_odd_address_is_refused_on_create_and_on_change`, `test_catcher_is_accepted_only_through_the_destination_allow_list`, `test_a_slack_url_off_the_base_is_refused` (`test_destinations.py`), `test_a_url_of_2048_characters_is_taken_and_one_more_is_not` (`test_strategies.py`) | the address is judged as it resolves then; it is judged again at each send (`test_a_name_that_now_resolves_privately_is_blocked_and_never_called`, `test_deliveries.py`; `test_a_ping_to_a_blocked_address_sends_nothing`, `test_ping.py`) |
| `409` `open_incidents` before a new address or a deletion | `test_open_incidents.py` | - |
| Switched off, what waits is skipped and does not come back | `test_switching_it_off_skips_what_is_pending_and_on_again_brings_nothing_back` (`test_open_incidents.py`) | one a worker has already taken up: the worker reads the destination again just before the request and sends nothing (`test_a_switch_off_between_the_claim_and_the_request_ends_the_delivery_unsent`, `test_delivery_races.py`); switched off after that, the request still goes out |
| Restored as it was until `purge_after`, then purged | `test_a_deleted_destination_waits_its_grace_period_and_comes_back_as_it_was` (every column of its row), `test_past_purge_after_it_cannot_be_restored_though_no_purge_ran` (`test_destinations.py`), `test_purge_destinations.py` | that the purge runs each night: it needs `beat` and a worker |
| Unique live names | `test_a_name_is_taken_while_live_and_free_once_deleted` (`test_destinations.py`), and at once, `test_destination_races.py` | - |
| Each change in the audit log | `test_each_change_writes_one_entry_with_only_what_changed` (`test_destinations.py`) | - |
| A test: its form, its limits, its result | `test_ping.py`, against a receiver and a relay played by the test | that Slack or a real mailbox shows it: `confirmed_by` `receiver` or `relay` means taken, not read. Asked for, a test is queued once: with the queue down at that moment it is lost (`test_a_failed_publish_is_logged_and_the_ping_still_answers_202`) |
| `health` follows the last attempt | `test_health.py` | an idle destination's health is as old as its `observed_at` |

#### Sending to a destination

Each notification (an incident opened, say) becomes one delivery per destination,
sent and retried on its own by the `deliveries` container
([ADR 0054](docs/adr/0054-delivery-per-destination.md)); one slow receiver never
holds back another.

- **What a webhook receives.** A `POST` of the JSON body, with `Content-Type:
  application/json` and the three headers of
  [Standard Webhooks](https://www.standardwebhooks.com/)
  ([ADR 0074](docs/adr/0074-standard-webhooks.md)): `webhook-id: <the delivery's id>`,
  `webhook-timestamp: <unix seconds>`, the attempt's time, and `webhook-signature:
  v1,<base64>`, the HMAC-SHA256 of `<id>.<timestamp>.<raw body>` with the
  destination's secret. Every attempt is signed again with its own time. How to check
  it: _Receiving alerts_. Its `User-Agent` is `Pulse-Webhook`, Slack's too: for
  filtering, not proof (_The name Pulse's requests carry_).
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
  mail clients thread them. It counts against the mail limits ([docs/OPERATIONS.md, _Sending mail_](docs/OPERATIONS.md#sending-mail)):
  over one, it waits for its place, past its retry window too, and nothing counts as
  tried: it ends no alert before `PULSE_DELIVERY_MAX_AGE_HOURS`, and leaves the hour's
  600 attempts to the other destinations. 300 alerts at once to one mailbox take 2
  hours at 100 mails an hour. A recipient refused for good fails it at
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
  a time per organization, 600 attempts an hour per organization. Past the 600 a
  delivery waits until the hour has room, even after its retry window ended: late,
  not given up. One whose worker died is tried again, after its window too. An
  attempt that fails after the window ends it.
- **Not sent.** A delivery older than `PULSE_DELIVERY_MAX_AGE_HOURS` is `expired`; one
  whose destination was deleted or switched off is `skipped`; one whose URL now
  resolves to a private address, or whose secrets no configured key opens, fails
  with nothing sent. DEBUGGING.md, _An alert did not reach a destination_, reads
  why. `failed` means it was tried and refused, tried until its window ended, or
  given up because 20 workers died sending it (`send_failed`, with the last attempt
  `lease_lost`): the waits between those tries grow to an hour, about 8 hours in all.
  `expired` means it waited past its age limit: never tried, or not again in time.
- **Unsent deliveries.** Every minute, the `deliveries` container sweeps each
  organization. It queues again the deliveries whose queue message was lost: one
  `pending` for 2 minutes past its time, or `sending` with a lease that ran out (its
  worker died). It takes at most 1000 of each per organization and run, the oldest
  first. A lost message is attempted about 3 minutes after it was due at most, plus
  its wait in the queue. Alerts are delayed, not lost, while Redis or the broker is
  down. Checks missed meanwhile are not recreated. After an outage of Pulse, each
  delivery younger than `PULSE_DELIVERY_MAX_AGE_HOURS` is tried again, one whose worker
  died in it too, however long ago its first attempt was. An outage can still end an
  alert: if that try fails and the retry window (counted from the first attempt) has
  passed, the delivery ends `failed`. So a receiver or a mail relay that is down for
  longer than the window loses it, until someone sends it again by hand. So does a
  fault that keeps killing the workers as they send, for about 8 hours (20 workers per
  delivery); shorter, the alert comes up to an hour after the repair. One older
  than `PULSE_DELIVERY_MAX_AGE_HOURS` ends `expired` with no further attempt. While the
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
  no attempt starts before). `next_attempt_at` can be after `retry_until`: a
  receiver's `Retry-After` past the window is waited for once, and the hourly
  limits, of attempts and of mails, until they have room; one whose workers died is
  tried again after it too. `fallback` is always `false` until fallback routes exist. `monitor_id` names the monitor it is about, still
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
  reason, attempts and times, stripped of the alert's content ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)), and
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
  At most 20 keys, and 2,048 bytes in all as compact JSON
  ([ADR 0023](docs/adr/0023-json-assertions.md)).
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
`up`, and enough of them open an incident of its own, of kind `latency`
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
- **`degraded` checks open and end a `latency` incident by the rule failed checks
  follow** (_Incidents and flap protection_): 3 in a row, or 9 of the last 30,
  open one, and 2 `up` ones in a row, or 10, end it. Its cause names the
  threshold: "3 checks in a row slower than 800 ms (team default)", or "9 of the
  last 17 answers slower than 800 ms (monitor)". Its alerts go where availability
  alerts go, with `"incident_kind": "latency"`.
- **The two kinds never mix.** Each opens and ends on its own checks, and only its
  own previous incident makes a `repeat`; both can be open at once. A slow answer
  is a correct one, so it counts towards the end of an availability incident. A
  monitor that is only slow is `degraded`, never `down`.
- **`down` checks are left out**: they say nothing about speed. Slow, slow,
  timeout, slow, slow opens nothing; the next slow answer opens it, once the
  timeout has left the last three checks. A `down` check between fast answers does
  not stop them resolving it.
- **A new threshold applies from the next check on**; checks already made keep
  their outcome. After it is raised, older slow answers count towards an incident
  only if they are over the new one too. An open latency incident whose threshold is removed ends after
  the passes it opened with, since no check is slow any more.
- **Maintenance acts on it as on availability** (_Maintenance windows_).

Try it on `flaky` ([docs/DEVELOPMENT.md, _flaky: a target you control_](docs/DEVELOPMENT.md#flaky-a-target-you-control)), made slower than one second:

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
incident resolves (ten, if the monitor had another within its last 30 checks), a
second alert goes out, and the page shows `up`.

### A monitor's breakdown

`GET /t/<slug>/monitors/<id>/breakdown/` counts a monitor's checks over the last
7, 30 or 90 days: by outcome, by status class and code, and by cause of failure,
with the uptime, the share of time in maintenance, the share of the time up that
was slow, and the p95 latency of every check and of correct answers only.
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
    "coverage_percent": 99.8,
    "unobserved_minutes": 85.0,
    "checks_due": 43227,
    "completion_percent": 99.76,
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
  other count, and the time they stand for is unobserved. The percentages are
  shares of time (_Status page_, How time counts): `uptime_percent` and
  `maintenance_percent` are the uptime endpoint's over the same window, and
  `slow_percent` is the share of the time up that was `degraded`: slower than the
  monitor's threshold (_Slow responses_), so 0 for a monitor that has none.
- `coverage_percent` and `unobserved_minutes` say how much of the window Pulse
  has a result for; with `per=day` each day has its own, so a gap shows on the day
  it happened. `checks_due` is how many checks the monitor's intervals asked for,
  and `completion_percent` the share of them that ran, `invalid` ones included.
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
- Every window starts at the top of an hour (`from`): the last 7 days asked for at
  12:40 start at 12:00, seven days ago.
- A p95 is the nearest rank: the smallest latency that at least 95% of the checks
  did not exceed. Over 7 days the checks themselves are counted, and the p95s are
  exact: a time one of them took. Over 30 and 90 days, once the hourly roll-up has reached into the window, its rows are
  read with the checks not summed up yet ([docs/OPERATIONS.md, _Data retention_](docs/OPERATIONS.md#data-retention)): the counts are the
  same, and the p95s are within
  5% of that latency, then rounded to a whole millisecond. Hours summed up before
  codes and causes were kept, which only development and load-test databases have, count in `checks`, `outcomes`, the percentages
  and `p95_latency_ms.all`, but have no codes, causes or `passing` latencies: there
  the classes and `no_response` add up to less than `checks`.

With `per=day`, `per_day` lists every UTC day of the window, oldest first, each
with its checks, outcomes, classes, the p95 of its correct answers and its own
`coverage_percent` and `unobserved_minutes`. The first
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
    "unobserved_minutes": 0.0
}
```

### Availability targets

A monitor or a team may have an availability target: the share of time that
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
- **Dated from the next UTC day.** `availability_target` is the target last set,
  `availability_target_from` the day it applies from, and
  `availability_target_in_force` the one that applies today. A target given when a
  monitor is created applies from that day. The last change of a day replaces the
  others, and sending the target in force again cancels a pending one. The report
  judges each day by the target in force on it, so a change moves no past verdict
  ([ADR 0065](docs/adr/0065-reports-by-time.md), part 3).
- **Audited**: the change is in `monitor.updated` or `team.updated`, before and
  after, as `"99.900"`.

### The reliability report

Three routes answer, for the whole organization, each team and each monitor, the share
of time it was up and the share it was slow, how much time was in maintenance or
unobserved, and the incidents, over the last 7, 30 or 90 days or a calendar month. It is the hand count acksession used to make for
its monthly reliability notes. Every member and every API key may read it; what it
counts and why: [ADR 0055](docs/adr/0055-reliability-reporting.md).

| Route | Answers |
| --- | --- |
| `GET /t/<slug>/reliability/` | the organization's figures, and `notes`, the rules in sentences |
| `GET /t/<slug>/reliability/teams/` | a page of its teams, each over all its monitors, with the verdicts on its targets |
| `GET /t/<slug>/reliability/monitors/` | a page of its monitors, each with the verdicts on its targets |

```bash
curl -s "localhost:8100/t/my-team/reliability/?month=2026-11" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
curl -s "localhost:8100/t/my-team/reliability/teams/?month=2026-11" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
curl -s "localhost:8100/t/my-team/reliability/monitors/?month=2026-11&team=3&limit=40" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

- All three take `days`, `month` and `team`. The two lists come by name then id, those
  without a name last, in pages: `limit` (20 unless given, 40 at most) and `offset`;
  follow `next` until it is null.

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

- **Availability is a share of time** (_Status page_, How time counts;
  [ADR 0065](docs/adr/0065-reports-by-time.md)). Each check counts for the time until
  the next one, at most its interval plus 10 seconds. Of the time observed outside
  maintenance (`observed_minutes`), the share not `down`. `degraded` counts as up;
  `slow_percent` is the share of the time up that was `degraded`. `down_minutes` is
  the time down.
- `availability_ratio` is that share, from 0 to 1, never rounded.
  `availability_percent` is a string: floored to two decimals, `"99.99+"` above
  99.99% and below 100%, and `"100.00"` only when no time was down. Every
  other percent is floored to two decimals. A ratio is `null` with no time observed.
- `checks`, `judged_checks` (outside maintenance), `down_checks` and
  `invalid_checks` ([ADR 0057](docs/adr/0057-pulse-side-network-failures.md)) are
  counts of checks, for reference: no share is taken of them but
  `completion_percent`, the share of `checks_due` that ran.
- **A team's and the organization's availability is the mean of their
  monitors'**, each monitor counting once however long it was monitored. The slow
  share is a mean of monitors too; `maintenance_percent` and `coverage_percent`
  are taken of all their monitors' time together. `worst_monitor` is the one with
  the lowest availability.
- **Time nobody observed is never up.** `coverage_percent` is the share of the
  time monitored outside maintenance that a result stands for, and
  `unobserved_minutes` the rest. `low_coverage` is true below
  `coverage_required_percent`, or with no time to observe, and `notes` gives the number of
  such teams and monitors. What is required is `PULSE_LOW_COVERAGE_PERCENT` (90) as each day
  was stored with it, so changing the setting changes no past period.
- **Hours summed up before Pulse recorded time are estimated** from their counts of
  checks; `notes` then says up to which day.
- **Each monitor over its own lifetime**: from its creation, to its deletion if it
  was deleted (with `deleted_at`). A deleted monitor still counts for the time it
  existed, after its purge too: its figures, incidents and verdicts stay, its name does
  not (`name` null; a note says a monitor without a name was purged;
  [ADR 0059](docs/adr/0059-purge.md)).
- **The past stays with the team of the time.** A monitor moved from ERP to Web
  on 14 November counts in ERP until then and in Web after, checks by the hour and
  incidents by the moment they opened; in the organization it counts once. `team`
  on a monitor is the last team it has figures in for the period. A team the
  monitor left keeps the incidents opened in it, and is listed for them even with
  no time of a monitor in the period (`monitors` 0).
- **Incidents** are given per kind. `count` is those open at any time in the
  period, `open` those still open at its end; `total_seconds` and
  `longest_seconds` their time inside it, in monitor-seconds (two monitors down
  for an hour make two hours). `recovered` and `closed_by_deletion` ended in the
  period, and `mean_seconds_to_resolve` is the mean whole length of the
  recovered ones.
- **Targets** (_Availability targets_): `targets` of a team or a monitor has one item
  for each stretch of days with one target, oldest first, `from` and `to` its first and
  last day. A target changed in the middle of a month gives two items, never an
  average; days without a target are in none. Each item has its own availability and
  coverage, those of its days. `met` is true when the exact availability ratio is at or
  above the target, so exactly at it is met, and false below. The organization has no
  target.
- **No verdict without evidence**: `met` is `null`, a miss included, and `reason` says
  why. `insufficient_coverage`: a monitor was observed less than its days required, or
  not at all; a team has no verdict while that is so of any of its monitors, one
  without a single result included; `low_coverage_monitors` names ten of them at most and
  `low_coverage_monitor_count` says how many there are. A monitor deleted before its first
  result stops its team's verdict for that stretch for good. One in
  maintenance the whole time does not. `estimated_time`: some of the
  time was summed up by v0.2.0, which did not record it.
- **The error budget** is the share of the observed time the target allows down,
  100 − target: 0.1% for 99.9. `budget_used_percent` is the share down as a
  percent of it, above 100 when overspent, and `budget_percent_left` is
  100 minus it, negative when overspent; used is rounded up and left down, so the
  two add up to 100. A monitor's budget is also in minutes of the time it was
  observed: `budget_minutes` is the allowed share of them, rounded down,
  `down_minutes` those down, rounded up, and `unobserved_minutes` those nobody
  observed, outside the budget. A month of 30 days fully observed, down for 0.05%
  of it against 99.9: met, 21.6 of 43.2 minutes, 50% used. These minutes are not
  incident time, which runs from an incident's opening to its end. A team's
  budget is in percent only: its availability is the mean of its monitors', so it
  has no minutes that agree with its verdict; each monitor shows its own.
- **No later change moves a verdict on stored days**: not a new target, interval or
  coverage setting, a move, a deletion or a purge. A missed target is information, not a
  contractual SLA.
- With `team`, a monitor is judged only on its days in that team, though `from` and `to`
  show the whole stretch: its verdict can differ from the one without `team`.
- `notes` says these rules in sentences, then how many teams and monitors have low
  coverage, then how many monitors were in no team for part of the period.

Complete days are read from each monitor's daily figures ([docs/OPERATIONS.md, _Data retention_](docs/OPERATIONS.md#data-retention)), and
the days not stored yet, today's and until about 00:10 UTC yesterday's, are
computed by the same statement, so a day reads the same either way. Up to three
days not stored yet are computed in the request; when more are missing (in the
hours after the upgrade, while the roll-up stores 400 days oldest first, or after
the hourly job stopped) the answer is 503 with `Retry-After: 900` until it has
stored them. A month older than the daily figures kept (`PULSE_DAILY_ROLLUP_DAYS`)
answers 400. Over 2,000 monitors, 90 days with three of them not stored yet, a page took
2.4 s at most on a development laptop; over 100 monitors, 0.2 s. A report that takes over
half a second, or comes after a second of the organization's reports in the last five, runs
one at a time for each organization, and only while Pulse is not busy with another long
request: otherwise 429 with `Retry-After: 5` and `"limit": "long_reports_at_once"`, so ask
for one page after the other. Past 20 s it is 503 with `Retry-After: 60`: ask for one team
or a past month ([ADR 0065](docs/adr/0065-reports-by-time.md), parts 5 and 6).

### The name Pulse's requests carry

Every request Pulse makes to a URL you gave it carries one of two `User-Agent` values,
exactly as written here:

| `User-Agent` | Sent with |
| --- | --- |
| `Pulse-UptimeCheck` | every check of a monitor, scheduled or "check now" |
| `Pulse-Webhook` | every alert and test to a webhook or Slack destination |

Use them where a firewall refuses bots or unknown clients (a check it refuses shows the
monitor `down`), and to leave checks out of your traffic figures.
Match the whole value: other products have "Pulse" in their names. Neither value holds a
version, and neither changes when Pulse or a library is upgraded. No header or setting
of a monitor or a destination replaces them.

The name is for filtering, not for trust: anyone can send it. Do not open anything
private to it, and never let a request past a firewall's other rules by the name alone.
Exempt the name only from the rule that refuses bots, or match it together with the
address Pulse's requests come from, which the operator of your Pulse installation knows.
A webhook proves itself by its signature (_Sending to a destination_).
Why these values: [ADR 0001](docs/adr/0001-shared-http-clients.md), amended 2026-12-28.

### Check now

`POST /t/<slug>/monitors/<id>/check/` is a diagnostic: it calls the URL once, with
the same address rules, timeout and verdict as a scheduled check, and answers what it
found. It records nothing. The monitor's state, uptime, incidents, alerts and next
check come from its scheduled checks only, so the answer gives both, side by side:

```json
{"outcome": "up", "ok": true, "status_code": 200, "latency_ms": 91, "error_type": null,
 "recorded": false, "state": "down",
 "open_incidents": [{"id": 31, "kind": "availability", "cause": "3 failed checks in a row",
                     "opened_at": "2026-11-25T09:38:02Z"}],
 "next_check_at": "2026-11-25T09:42:00Z"}
```

Here the service answers again, but its incident stays open until enough scheduled
checks in a row pass (`time_to_resolve_s`). On a slow monitor, shorten `interval_s`:
if the last result is older than the new interval, the next check is due at once. Why:
[ADR 0002](docs/adr/0002-layering.md), amended 2026-12-25.

The api waits for the target meanwhile, so one "check now" runs at a time in an
organization, and `WEB_CONCURRENCY` - 1 in all of Pulse (1 by default). With no place
free the answer is `429` with `Retry-After: 5` and `"limit": "checks_now_at_once"`, and
nothing is called; the api logs `check_now_refused`. Scheduled checks run in the worker
and never wait for one. Why:
[ADR 0010](docs/adr/0010-check-deadline.md), amended 2026-12-26.

### Incidents and flap protection

Every scheduled check's result feeds a small state machine (`monitors/incidents.py`):

| Pattern | Opens when | Ends after |
| --- | --- | --- |
| `outage` | the last **N** checks failed (3) | **M** passes in a row (2) |
| `repeat` | the same, and the previous incident ended within the last 30 checks | 10 passes in a row |
| `intermittent` | the newest check failed, and 9 of the last 30 did | 10 passes in a row |

- Anything else (a single failed check between successes, not enough checks yet)
  does nothing. Networks blip; alerting on every blip trains people to ignore alerts.
- **A fault that comes and goes is one incident.** A target that fails every other
  check opens one `intermittent` incident, not none; one that fails 3 checks and
  passes 2, over and over, opens two, not one every five checks.
- **An incident keeps the rule it opened with.** Its pattern and the passes that
  end it are stored when it opens. Changing N, M, the interval or
  `PULSE_RAW_CHECK_DAYS` changes the next incident, never an open one.
- **A slow monitor uses smaller numbers**, because it has fewer checks in a week: a
  daily one opens at 3 failed of 7, and ends after 3 passes. The table is in
  [docs/CONFIGURATION.md, _Slow monitors_](docs/CONFIGURATION.md#slow-monitors).
- **A lost check counts neither way.** It never counts towards the passes that end an
  incident, and the passes already seen still do. A gap in checking longer than the
  freshness limit (3 intervals, at least 3 minutes) starts the 9 of 30 again.
- An `intermittent` incident shows the monitor `down` although some requests
  succeed, and it lasts until the service is steady: its length is not downtime.
  Uptime comes from the checks.
- A monitor never has two open incidents of the same kind: the state machine won't
  ask for one, and the database forbids it anyway (see _Rules the database enforces_).
  Incidents carry a `kind`: `availability`, opened by failed checks, or `latency`,
  opened by slow answers (_Slow responses_). The same state machine runs once per
  kind, over the same last checks; for `latency`, a failed check is a `degraded`
  one, and `down` checks are left out.

N and M are settings: `PULSE_FAIL_THRESHOLD` (default 3) and `PULSE_OK_THRESHOLD`
(default 2). The decisions are pure functions (no Django, no database) over the
recent results; `incident_rules.evaluate_incidents()` loads those from Postgres, calls
them, and applies the answer. How to choose N and M:
[docs/CONFIGURATION.md, _Choosing N and M_](docs/CONFIGURATION.md#choosing-n-and-m).
What each case does, and why these numbers:
[ADR 0004](docs/adr/0004-incident-detection.md), amended 2026-12-25.

Each incident also keeps what it opened on: its first failed check, the last one's
error and status code, how many failures it took and the interval. Raw checks are
gone after a week; these stay with the incident.

### Deleting a monitor

`DELETE /t/<slug>/monitors/<id>/`, by whoever may delete it (its team's lead, an
admin or the owner), answers 204. The monitor is not erased:

- From the commit on it is gone from every answer: its detail and every
  `/monitors/<id>/...` route answer 404, the list and its filters leave it out,
  and so do the status page and `status/live`. It is never checked again, and a
  check already running saves nothing.
- Its checks, hourly rows, incidents and alerts stay, with the monitor, until its
  `purge_after`: `deleted_at` plus `PULSE_GRACE_DAYS` days (default 30), stored when
  it is deleted, so changing the setting later changes nothing already deleted.
  Until then it can be restored (_Restoring a deleted monitor_). The night after,
  the purge removes it for good, keeping its daily figures for the reliability
  report and its delivery history, stripped of content ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)).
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
  as for a new monitor, and that one is never a `repeat`. Uptime still includes
  the checks from before.
- Raw checks are kept `PULSE_RAW_CHECK_DAYS` days (7 by default), deleted or not. A
  monitor restored later than that has their hourly sums, which uptime reads, and
  `latest_check` null until its next check
  ([docs/OPERATIONS.md, _What the grace period keeps_](docs/OPERATIONS.md#what-the-grace-period-keeps)).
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

Each `yes` under `/t/<slug>/` is held by `test_a_repeated_request_leaves_the_rows_as_the_first_did`
(`tests/orgs/test_every_route.py`): it sends the request twice, one after the other, as the
organization's owner, with one body per route (for a destination also with
`?confirm=true`), and every row of `public` and of the organization's schema is the same
after both. Leaving is sent by a member, and by an owner who is the last one there. The
restore of an organization has its own (`tests/orgs/test_organization_restore.py`). Neither
covers a change somebody else makes in
between, two requests at the same moment, or what is not a row: a log line, a cached page.
An API key's requests, a `GET` too, move its `last_used_at`.

| Endpoint                                      | Idempotent?    | Why                                                                                                                                                                        |
| --------------------------------------------- | -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET` (all)                                   | yes            | reads only, changes nothing                                                                                                                                                |
| `PATCH /monitors/<id>/`                       | yes            | it sets fields to values; setting `timeout_s` to 10 twice still leaves 10                                                                                                  |
| `DELETE /monitors/<id>/`                      | yes            | after the first call the monitor is gone, and a second call changes nothing. The _response_ differs (204, then 404), but idempotency is about the effect, not the response |
| `POST /monitors/<id>/restore/`                | yes            | after the first call the monitor is live; a second answers 404 and changes nothing                                                                                         |
| `DELETE /t/<slug>/`                           | yes            | after the first call the organization is deleted; a second answers 404 and changes nothing: `purge_after` keeps the first deletion's time                                   |
| `POST /me/organizations/<slug>/restore`       | yes            | after the first call the organization is back; a second answers 404 and changes nothing                                                                                    |
| `POST /monitors/`                             | no             | each call tries to create a new monitor (the second one gets 409 only because names are unique)                                                                            |
| `POST /monitors/<id>/check/`                  | no             | each call makes a new request to the target; nothing is recorded (_Check now_)                                                                                             |
| `POST /invites/`                              | no             | each call makes a new invite with a token of its own, and each works until used, revoked or expired: after a lost answer, revoke the extra one                             |
| `DELETE /invites/<id>/`                       | yes            | after the first call the invite is revoked; a second answers 404 and changes nothing                                                                                       |
| `POST /invites/<id>/resend/`                  | no             | each call makes a new token and mails it, and the one before stops working; at most `invite_resends_per_hour` a clock hour                                               |
| `PATCH /members/<id>/`                        | yes            | it sets the role; the same role again changes nothing                                                                                                                      |
| `DELETE /members/<id>/`                       | yes            | after the first call they are out; a second answers 404 and changes nothing                                                                                                |
| `POST /leave`                                 | yes            | after the first call you are out, or the organization is deleted; a second answers 404 and changes nothing                                                                 |
| `POST /ownership/`                            | yes, in effect | after the first call the other admin is the owner; a second answers 403 `role_not_allowed`, since you are no longer the owner, and changes nothing                      |
| `POST /teams/`                                | no             | each call tries to create a new team (the second one gets 409 only because names are unique, ignoring case)                                                                |
| `PATCH /teams/<id>/`                          | yes            | it sets the name, the default threshold and the availability target; the same values again leave them                                                                    |
| `DELETE /teams/<id>/`                         | yes            | after the first call the team is gone; a second answers 404 and changes nothing                                                                                            |
| `PUT /monitors/<id>/team/`                    | yes            | it sets the monitor's team; the same team again writes nothing                                                                                                             |
| `PUT`, `DELETE /monitors/<id>/contact/`       | yes            | it sets or clears the contact; the same again writes nothing |
| `POST /monitors/<id>/incidents/`              | no             | each call tries to open an incident (the second one gets 409 only while one of that kind is open) |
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
daily figures, [docs/OPERATIONS.md, _Data retention_](docs/OPERATIONS.md#data-retention)), `incidents`
(one row per outage; `resolved_at` is empty while it's open), `alerts`, `monitor_team_periods` (which team each monitor was in, and when: written
by a trigger on `monitors` whenever a monitor is created or its team changes,
whoever writes it, [ADR 0055](docs/adr/0055-reliability-reporting.md)),
`monitor_interval_periods` (when each monitor was monitored, and at which interval,
written the same way, [ADR 0065](docs/adr/0065-reports-by-time.md)), `folded_hours`
(one row for all the changes of a monitor's interval inside one past hour),
`monitor_target_versions` and `team_target_versions` (from which UTC day each
availability target applies, written with every change of one),
`purged_monitors` and `incident_summaries` (what the purge keeps of a monitor and
its incidents for the reliability report, [docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)), `api_keys`,
`audit_events` ([docs/OPERATIONS.md, _What is recorded_](docs/OPERATIONS.md#what-is-recorded)), and its `destinations`, `notifications`,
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
  Slack destinations cannot be read ([docs/CONFIGURATION.md, _The secrets key_](docs/CONFIGURATION.md#the-secrets-key)).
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
  42 per organization (its 22 tables, `django_migrations` included, and 20
  sequences) and 238 more, for `public`, the template and Postgres's catalog.
  Measured on 2026-12-26 with the dump held on its output (Postgres 16): 280 locks
  with one organization, 700 with eleven. Postgres has `max_locks_per_transaction`
  times `max_connections` lock slots for the whole server, 6,400 by default, about
  150 organizations. `compose.yaml` runs `postgres` with
  `max_locks_per_transaction=512`: 51,200 slots, about 1,210 organizations, for
  20 MB of shared memory. Past them `pg_dump` fails with `out of shared memory`:
  no new backup is made, and `backup` turns unhealthy. Every session's locks share
  those slots, so raise the setting when a dump takes half of them, at about 600
  organizations: 1,024 bears about 2,430 for 24 MB more, once `postgres` restarts.
  Each new table or sequence in an organization's schema adds one lock per
  organization (ADR 0029, amended 2026-12-26).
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
loaded into Python. A second read-only statement gives its time
(`uptime.TIME`, _Status page_), one row per day. The SQL and the plans below
were measured when the index was added (migration `monitors.0002`), when a check
still had an `ok` column; that column is gone (`monitors.0020`), and today's query
counts `outcome` instead and takes the p95 with `percentile_disc`, as `make explain`
shows, on the index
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
| A monitor and a team have one target per UTC day, null or from 90 to 99.999 | `uq_monitor_target_version`, `uq_team_target_version` (unique on the id and `effective_from`), `ck_monitor_target_version_range`, `ck_team_target_version_range` (checks) | 500, a bug: a change holds the row's lock and replaces the day's version |
| A monitor expects classes `2xx` to `5xx` and codes 200 to 599, at most 20 codes, and at least one class or code | `ck_monitor_status_classes_valid`, `ck_monitor_status_codes_valid`, `ck_monitor_expects_a_status` (checks), also the serializer's rules: the API answers 400 before Postgres sees it | 500, a bug      |
| One organization per slug     | `uq_organization_slug` (unique)                                                          | 409             |
| An organization's schema is named after its id, and is no other's | `ck_organization_schema_name_is_id` (check: `org_` and the id, or `public`), `uq_organization_schema_name` (unique) | 500, logged at ERROR: ids and schemas disagree |
| One public id per organization | `uq_organization_public_id` (unique)                                                    | 500             |
| One account per email         | `uq_user_email` (unique), `ck_user_email_lowercase` (check)                              | 409             |
| A membership's role is `owner`, `admin` or `member`, and an organization has one owner at most | `ck_membership_role` (check), `uq_membership_one_owner` (partial unique index on `organization_id` `WHERE role = 'owner'`) | 500, a bug: invites and role changes give `admin` or `member` only, and sign-up makes the one owner |
| One membership not ended per person per organization | `uq_membership_user_organization` (unique on `(user_id, organization_id)`: an ended one has no `user_id`) | 409 on accepting an invite |
| An ended membership has no account, and only an ended one says whose it was | `ck_membership_former_user` (check) | 500, a bug |
| One current team per monitor, and a period never ends before it starts | `uq_monitor_team_open` (partial unique index on `monitor_id` `WHERE until IS NULL`), `ck_monitor_team_period` (check); only the trigger writes the table | 500, a bug |
| A monitor's interval periods never overlap (so at most one is open), and a period never ends before it starts | `ex_monitor_interval_overlap` (exclusion constraint on the monitor and its times), `ck_monitor_interval_period` (check); only the trigger and an organization's restore write the table | 500, a bug |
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

Pulse checks on its own, with Celery:

```
beat ──every 10 s──▶ redis ──▶ scheduler: enqueue_due_checks(), in each organization's schema in turn
                                  │  claim: SELECT id FROM monitors WHERE next_check_at <= now()
                                  │         FOR UPDATE SKIP LOCKED, then next_check_at = its slot + interval_s
                                  │         (now() + interval_s once a whole slot was missed)
                                  └─▶ redis ──▶ worker: run_check(monitor_id)  (one message per claimed monitor)
                                                   │  lock:<schema>:monitor:<id> in redis, skip if another worker holds it
                                                   └─▶ services.check_monitor()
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

**Who is told.** An opening goes to every active destination of the organization; with
none, to nobody, which is a WARNING `alert_not_routed` in the log.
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
{"version": 1, "event_id": "5f0f7a52-3c1e-4d0b-8a57-9d3f2b6c1e84",
 "event": "incident.resolved", "organization_id": "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07",
 "organization": "acme", "occurred_at": "2026-11-10T03:19:22Z",
 "delivery_id": "c2a9e6d4-71b8-4f35-b0de-64f1a7c95d20", "attempt": 1,
 "alert_id": 52, "monitor": "flaky",
 "monitor_id": 15, "incident_id": 37, "incident_kind": "availability",
 "cause": "3 failed checks in a row", "opened_at": "2026-11-10T03:18:42Z",
 "resolved_at": "2026-11-10T03:19:22Z", "downtime_seconds": 39,
 "closed_reason": "recovered", "incident_state": "resolved", "fallback": false}
```

`incident_kind` is `availability` or `latency` (_Slow responses_), and `cause`
is why it opened: Pulse's words, or, for an incident opened by hand, that person's
text, which can be empty. `downtime_seconds`, `null` in
an `opened` alert, is how long the incident lasted, for either kind: for a
latency incident, how long the monitor was slow; for an intermittent fault, how
long until it was steady again, not how long it was down. Its name stays until
`version` 2. `closed_reason` says how the incident ended: `null` while it was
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
hold is over ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)), so a receiver never tells organizations apart by it.
`alert_id`, `monitor_id` and `incident_id` are counted per organization.

#### Receiving alerts

For whoever writes a webhook's receiver. Pulse signs its requests as
[Standard Webhooks](https://www.standardwebhooks.com/) says, so check each one with a
library of that name before you act on it: there is one for Python, JavaScript, Go,
Java, Ruby, PHP, C#, Rust and Elixir
([the list](https://github.com/standard-webhooks/standard-webhooks/tree/main/libraries)).
Give it the destination's secret as you got it, `whsec_` included, and the raw bytes of
the body, before any parsing.

In Python (`pip install standardwebhooks`):

```python
from standardwebhooks import Webhook


def received(headers, raw_body, secret, organization_id):
    """The alert, or an exception for a request to refuse with 401."""
    alert = Webhook(secret).verify(raw_body, dict(headers))
    if alert["organization_id"] != organization_id:
        raise ValueError("another organization's alert")
    return alert
```

In JavaScript (`npm install standardwebhooks`):

```javascript
import { Webhook } from "standardwebhooks";

// The alert, or an exception for a request to refuse with 401.
export function received(headers, rawBody, secret, organizationId) {
  const alert = new Webhook(secret).verify(rawBody, headers);
  if (alert.organization_id !== organizationId) {
    throw new Error("another organization's alert");
  }
  return alert;
}
```

`headers` is a plain object, as Node's `req.headers` is. A fetch `Headers` (Next.js, Workers,
Deno) is not: pass `Object.fromEntries(headers)`, or every request is refused.

Store the organization's id beside the secret, when you make the destination:
`organization_id` in the answer of `GET /t/<slug>/`. Comparing it matters as soon as the
receiver serves a second organization: whoever holds one organization's secret can sign a
body that names another. Give each destination a URL of its own, so that the URL, not the
body, says which secret and which organization to check.

The library refuses a body, an id or a time that is not the one Pulse signed, and a time
more than 5 minutes from your clock, in either direction: keep the clock synchronized
(NTP). It does not drop repeats. That part is yours: remember the `webhook-id` header,
which is signed and is also the body's `delivery_id`, together with the alert, only once
it is stored, and answer a repeat 200. If you remember it first and then fail to store
the alert, you drop Pulse's retry and the alert is lost.

**Without a library**, the same check in Python (`headers` ignores case, as every web
framework's do):

```python
import base64
import hashlib
import hmac
import json
import time

WINDOW_S = 300


def received(headers, raw_body, secret, organization_id):
    """The alert, or ValueError for a request to refuse with 401."""
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    if not key:
        raise ValueError("no secret")
    timestamp = headers.get("webhook-timestamp", "")
    signed = f"{headers.get('webhook-id', '')}.{timestamp}.".encode() + raw_body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    expected = b"v1," + base64.b64encode(digest)
    if not any(
        hmac.compare_digest(expected, given.encode())
        for given in headers.get("webhook-signature", "").split(" ")
    ):
        raise ValueError("bad signature")
    if abs(time.time() - int(timestamp)) > WINDOW_S:
        raise ValueError("stale timestamp")
    alert = json.loads(raw_body)
    if alert["organization_id"] != organization_id:
        raise ValueError("another organization's alert")
    return alert
```

The key is what the text after `whsec_` decodes to, not the text itself. The signature
header is a list separated by spaces, one value today: accept if any matches, compare in
constant time, and ignore values that do not start with `v1,`. A genuine request
is rarely more than 15 s old when it leaves Pulse but can be 135 s, so never use a window
shorter than that plus your clock's error ([ADR 0054](docs/adr/0054-delivery-per-destination.md), _Signed time and version_).

**The window and the ids do different jobs.** The window stops someone who captured
a request from sending it again later. The ids stop Pulse's own repeats, which are
signed afresh and can come days later: keep them at least 7 days, the longest Pulse
goes on by itself (`PULSE_DELIVERY_MAX_AGE_HOURS`, 168 at most). A person can send a
`failed` delivery again even later (_The delivery log_): if acting twice would do
harm, keep the ids for good.

**Which id names what:**

| Field | Names | Use it to |
| ----- | ----- | --------- |
| `delivery_id`, also the `webhook-id` header | one event for one destination: the same on every attempt | drop repeats |
| `event_id` | the event: the same at every destination told of it | match one event received by two of your destinations |
| `attempt` | this request of the delivery, from 1 | see that it was tried before |
| `organization_id` | the organization, for good | tell organizations apart |
| `alert_id`, `monitor_id`, `incident_id` | counted per organization | read and support only |

**`occurred_at` and `fallback`.** `occurred_at` is when the event happened, not when it
was sent: when the incident opened or ended, the same on every attempt; in a `ping`,
the time of the test. The time a request was sent is `webhook-timestamp`. `fallback`,
in an alert, is always `false` today: it is there for alerts sent by a fallback route,
which Pulse does not have yet.

**Events.** `incident.opened`, then `incident.resolved` (it recovered) or
`incident.closed` (it ended without recovering: its monitor was deleted); each says
in `incident_state` how the incident stands at this attempt, so a late `opened` can
already say `resolved`. `ping` is a test of the destination, with `destination_id`
and `sent_at` in place of the incident's fields; its `event_id` and `delivery_id`
are both the test's id.

**What may change.** `version` is 1. New events and new fields can appear without a
new version: ignore an `event` or a field you do not know, and answer it 200. A
change that would break a receiver, in the body, the headers or the signature, is
marked as breaking, and the [upgrade notes](docs/upgrade/) say what to do: read them
before each upgrade. From 1.0.0 on it is also announced in the release notes at least
90 days and one release before what it replaces stops being sent (_API_,
_Compatibility_). A body changed that way says `version` 2.

**What to answer.** 200 once you have stored it. Refuse a bad signature or a stale
timestamp with 401: Pulse retries it, signed again, for
`PULSE_DELIVERY_RETRY_MINUTES`. Which answers stop the retries: _Sending to a
destination_, _Answers_.

**Changing the secret.** A webhook keeps its secret for as long as it exists. To
replace it, make a second destination with the same URL, accept both secrets in the
receiver, then delete the first once it has no open incident (its endings would not
come). An event sent while both exist comes from each, with the same `event_id` and
two `delivery_id`s. After a leak, stop accepting the old secret at once: what is
still sent with it is refused and retried in vain.

### Maintenance windows

A planned deploy is not an outage. `PATCH /t/<slug>/monitors/<id>/` with
`{"maintenance_until": "<ISO datetime in the future>"}` puts a monitor in
maintenance until then; `null` ends it now. While it lasts:

- Checks still run and are saved, each marked `during_maintenance`, and uptime
  leaves their time out: `maintenance_percent` sits next to every `uptime_percent` (the
  uptime endpoint, the status page), so a long window cannot quietly flatter the
  figure. With every check of the 7, 30 or 90 days in maintenance, uptime is
  `null`, not 100.
- No incident of either kind opens, and no alert is sent for one.
- An outage that began before the window is still an outage: while an
  availability incident opened before the window is open, its checks are not
  marked, so their time counts in uptime, and it resolves as usual once enough checks
  pass, during the window too. A latency incident opened before the window resolves
  the same way, after enough fast checks; it does not change which checks are marked.
- An incident opened by hand during the window, to announce the deploy, stays open
  until the window has ended and checks pass, and the window's checks stay marked.
  Open the window first, then the incident: one opened before the window counts as
  an outage. One still open after its window counts as an outage in the next.
- After the window, an incident opens on failing checks made after it, N in a row
  or 9 of 30, or a latency incident on slow ones: those in the window or before it
  do not count. A deploy that ends broken is found N checks after its window, like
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
`stale`, `not_checked_since`, `uptime_percent` (time in maintenance left out), `maintenance_percent`,
`p95_latency_ms`, `coverage_percent` and `unobserved_minutes` over the last 90 days, and its three latest incidents opened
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
times out after 30 s is older than one that started 5 s after it, so it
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

**How time counts.** Each check stands for the time from its start until the next
check starts, at most its interval plus 10 seconds (plus half the interval, below
20 seconds), and never past the monitor's deletion. The time it stands for is up,
slow or down as the check was, or in maintenance if it ran in a window. The interval
is the one in force when the check ran, so changing it later moves no past figure.

- `uptime_percent`: of the time observed outside maintenance, the share not down.
- `maintenance_percent`: of the time monitored, the share in maintenance.
- `coverage_percent`: of the time monitored outside maintenance, the share a result
  stands for. The rest is `unobserved_minutes`: no check ran in time, or the check was
  `invalid`. It is never counted as up. Coverage is rounded down, the minutes up, so
  100 and 0 mean all of it.

A monitor's time starts 10 seconds after its creation or restore, when its first
check can have run, and stops at its deletion. A monitor checked every minute for 4
hours and then not at all for 20 reads 100% up, 16.66% covered and 1,200 minutes
unobserved over that day; one checked once a day, as configured, is fully covered.
The uptime endpoint, the breakdown and the reliability report count the same way
([ADR 0065](docs/adr/0065-reports-by-time.md), part 2). The uptime endpoint and the
breakdown also give `checks_due` and `completion_percent`; the public page says how
much was observed, not how many requests Pulse made.

```bash
curl -s localhost:8100/t/my-team/status | python -m json.tool
```

The page takes at most ten queries whatever the number of monitors, and they
add up 90 days: finished days from `check_days`, the rest from hourly sums and
checks. So it is cached in Redis under `status:page:<release>`
(`<release>` is `info.version` of `docs/openapi.yaml`, shown on `/docs`; releases
up to 0.2.0 used `status:page`), one per organization (the key starts with
its schema), for
`PULSE_STATUS_CACHE_SECONDS` (default 15): a request returns the cached page if
there is one, otherwise builds it, stores it and returns it. When a public
monitor's incident opens or resolves the key is deleted, with the previous release's while both
serve during a roll, so the next visitor sees the change at
once instead of up to 15 s later; so does a public
monitor created, deleted or restored, and a change to its name, visibility, interval or
maintenance window. Nothing about a private monitor moves the
page, not even its `generated_at`. A window that ends by itself, at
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
90 days of coverage it adds "observed <n>% of the period" to the monitor's
numbers.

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

- **Behind HTTPS too.** With `PULSE_HTTPS=true` (every host behind a TLS proxy),
  plain HTTP is redirected to HTTPS, and checks never follow redirects. The
  monitor calls `api` directly over HTTP, so `/ready/pipeline` is exempt from that
  redirect, like `/health` and `/ready` (`SECURE_REDIRECT_EXEMPT` in
  `config/settings.py`, ADR 0042 amended 2026-12-17): it answers the pipeline's
  state, not a `301`.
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

With 80 s, the worker's log says `worker: Warm shutdown (MainProcess)` and nothing
about the check: it was `up`, and a healthy check writes no line
([docs/OPERATIONS.md, _What a check writes_](docs/OPERATIONS.md#what-a-check-writes)).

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
  creates its destinations (_Alert destinations_); one with none is not alerted:
  `make without-destination` lists them. Keep the line until the next release, so the
  previous version starts on a rollback; then remove it.
- **Behind the proxy, every page redirects to itself until the browser gives up**
  (`ERR_TOO_MANY_REDIRECTS`): `PULSE_HTTPS` is `true` but the proxy does not send
  `X-Forwarded-Proto: https`, so Pulse sees plain HTTP every time. Make the proxy set
  it ([docs/DEPLOY.md, _TLS in front of Pulse_](docs/DEPLOY.md#tls-in-front-of-pulse)), or set `PULSE_HTTPS=false` and `make up` until it does.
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
  Set the relay ([docs/OPERATIONS.md, _Sending mail_](docs/OPERATIONS.md#sending-mail), steps 3 and 4).
- **`(pulse.W004)` in the log at start**: `PULSE_PURGE_ENABLED=false` outside
  development. Pulse starts, and what was deleted is kept past its grace period:
  the purge only logs what it would remove ([docs/OPERATIONS.md, _The purge_](docs/OPERATIONS.md#the-purge)). Set it back to `true` in
  `.env`, then `make up`, once the purge may run again.
- **Every process stops at start with `(pulse.E042) public.<table> has the name of
  a tenant app's table`**: a table of an organization's schema was made in
  `public`, by a migration or a statement typed in `make psql` without a search
  path. Pulse refuses to serve until it is gone: [DEBUGGING.md](DEBUGGING.md),
  _A process stops at start with pulse.E042_, finds out what it is and removes it.
- **`make up` stops at `migrate_all` with `(pulse.E014)`**: a threshold is more
  than `PULSE_RAW_CHECK_DAYS`, so a monitor checked once a day might never reach it
  ([docs/CONFIGURATION.md, _Choosing N and M_](docs/CONFIGURATION.md#choosing-n-and-m)). Follow the hint: lower the threshold in `.env`, or raise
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
  [docs/CONFIGURATION.md](docs/CONFIGURATION.md). Correct it, then `make up`.
- **`dump failed:` in `make logs SERVICE=backup`, or `backup` unhealthy**: the
  reason follows (a wrong `POSTGRES_PASSWORD`, `No space left on device`,
  `timed out after 10800 s`). With `could not resize shared memory segment` before
  `No space left on device`, Postgres's shared memory is full, not the disk:
  [DEBUGGING.md, _Postgres's shared memory fills up_](DEBUGGING.md#postgress-shared-memory-fills-up).
  The earlier dumps are kept; `make backups` lists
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
  ([docs/OPERATIONS.md, _Onboarding a customer organization_](docs/OPERATIONS.md#onboarding-a-customer-organization)), or join another with an invite's token.
- **Signup answers 503**: with `Retry-After: 5`, other signups were being created,
  or another with the same email had not finished, and this one waited longer than
  `PULSE_SIGNUP_LOCK_TIMEOUT_MS`; try again. With
  `Retry-After: 30`, the template schema is missing, or behind or ahead of the
  code that is running (the log says which, under `organization not created`):
  `make migrate` with the deployed code, or finish the deploy.
- **A monitor on `http://api:8000/ready` reports `wrong_status` with 400**: `api`
  is missing from `DJANGO_ALLOWED_HOSTS`. `blocked` means it is missing from
  `PULSE_ALLOWED_PRIVATE_HOSTS`, or is on an address no list opens, such as
  `127.0.0.1` ([ADR 0071](docs/adr/0071-addresses-no-allow-list-opens.md)).
- **A monitor on an `https` URL reports `tls`**: the service's TLS handshake
  failed. Its certificate is expired, self-signed, or for another name, or the
  server and Pulse share no TLS version. The check is `down`. It is usually the
  service's failure; a proxy or firewall on the path that cuts handshakes gives
  `tls` too, so check the certificate first, then the path.
- **`denied` when pulling `ghcr.io/<owner>/pulse` or `pulse-backup`**: both
  packages are public (_Releases_), so the name is wrong (a mirror's `PULSE_REGISTRY`, or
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
  are left in the minute. With `"limit": "checks_now_at_once"`: another "check now"
  is still running. `slow_lookups_at_once` and `lookup_seconds_per_minute`: the host of
  a new monitor or destination is looked up while you wait, and its name servers are
  slow, or the lookups took their time of this minute (10 seconds for you or your API
  key, 15 for your organization). Nothing was
  saved; send it again after `Retry-After`. `long_reports_at_once`: a reliability report
  that takes long, while another one, a "check now" or a slow lookup runs. A 429 on `/login` with the right password, from an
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
  member list, invites, promoting, demoting or removing: those are the owner's and admins',
  inviting an admin and promoting or demoting the owner's alone (_People_).
- **`password authentication failed for user`**: Postgres only applies `POSTGRES_PASSWORD`
  when its data volume is first created. If you changed the password in `.env` later,
  reset the database with `docker compose down -v` (deletes all data), then
  `make up`, which migrates first and then starts the stack.

## Releases

A release is a version tag on `main`. The tag is made by merging the release pull
request (_Cutting one_), and runs `.github/workflows/release.yml`, one job after the
other ([ADR 0053](docs/adr/0053-deployment-artefact.md)):

| Job | Does |
| --- | --- |
| `version` | checks that the tag is the API version the docs show; nothing is pushed when it fails |
| `build` | builds the two images, `pulse` (api, worker, deliveries, scheduler and beat) and `pulse-backup` (the backup service), and pushes each to GitHub's registry by its digest only, with no tag |
| `ci` | every check of a pull request ([docs/DEVELOPMENT.md, _Continuous integration_](docs/DEVELOPMENT.md#continuous-integration)), on the tagged commit, with those two images pulled by digest instead of built: the bytes tested are the bytes that ship |
| `promote` | gives the same two digests, `ghcr.io/<owner>/pulse` and `ghcr.io/<owner>/pulse-backup`, the tag `<tag>`, then moves `latest` to them, unless this is a pre-release or `latest` names a newer release. It reads every tag of both images before it writes one, and refuses, with nothing changed, when `<tag>` names another digest, a tag cannot be read, or the version `latest` names is unclear. Then it reads each tag back, and lists the digests in the run's summary under _Images_ (`.github/promote_images.py`) |
| `notes` | publishes the release page: the upgrade notes written on `main`, those two digests and the changelog, with the digests attached as `release-images.txt` (_Cutting one_, step 4) |

A failed check leaves the candidates untagged in the registry, where nothing pulls
them. A release's own image and attestation are listed as untagged versions too:
delete a candidate by hand (the package's page on GitHub, _Package settings_) only
after checking its digest against every tag
([docs/DEPLOY.md, _The two images_](docs/DEPLOY.md#the-two-images)).
Started by hand on `main` (_Actions_ tab, _Release_, _Run workflow_), the workflow
is a rehearsal: `build` and `ci` run, the tag check and `promote` do not, and
nothing is tagged. Started on another branch, it builds nothing. A tag builds
the commit it names: from this release on, `version` refuses a commit that `main`
does not contain. That catches a mistaken tag, not an admin of the repository, who
can edit the check out on a branch or tag an older commit without it. Only tag a
commit on `main` (_Cutting one_). A ruleset, which an admin can edit or delete, says who
can create a `v*` tag, and so start a release: the repository's admins, and the key that
_Release tag_ gets once a release is approved ([docs/DEVELOPMENT.md, _The release
approval_](docs/DEVELOPMENT.md#the-release-approval)). Once the tag exists, anyone
with write access can publish or edit its release until `release.yml` has published it.

Release runs never overlap: a run waits for the one before it. GitHub keeps one
waiting run at most, so a third run started meanwhile cancels the waiting one. Start
the cancelled run again from its page: _Re-run all jobs_ if `promote` never started in
any of its attempts, otherwise _Re-run failed jobs_ (_Cutting one_, step 3).

Each published image carries an SPDX SBOM (every package in it, with its version)
and SLSA provenance (the commit, the Dockerfile and the workflow that built it),
stored next to it in the registry; they are not signed
([ADR 0043](docs/adr/0043-supply-chain-checks.md)). To read them, from any shell
with Docker:

```bash
docker buildx imagetools inspect ghcr.io/<owner>/pulse:v0.2.0 --format '{{ json .SBOM }}'
docker buildx imagetools inspect ghcr.io/<owner>/pulse:v0.2.0 --format '{{ json .Provenance }}'
```

The same works for `ghcr.io/<owner>/pulse-backup`, from v0.3.0 on.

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

Its upgrade notes are written before it, in `docs/upgrade/from-v<the last
release>.md` (`docs/upgrade/from-v0.2.0.md` for v0.3.0): each pull request that
changes what an operator or a client must do adds its item there, and the first
one copies `.github/release-notes-template.md` to that name. They hold _Before
upgrading_, _Highlights_ (optional) and _Deprecated_, written by the template's
comments. Once a version bump makes the release different from `PREVIOUS_RELEASE`,
CI fails while the file is missing or unfinished (`tests/test_release_notes.py`),
naming each problem. To check it before pushing, in the checkout:

```bash
python .github/release_notes.py check docs/upgrade/from-v0.2.0.md
```

It prints `docs/upgrade/from-v0.2.0.md: nothing stops it from being published.`,
or each problem (a comment or a `vX.Y.Z` left in, a missing section, no bold first
line, a link that is not a path from `docs/upgrade/` to a file of the repository)
and exits 1. Every statement is checked against the code; links are relative to
the file (`../DEPLOY.md#running-one`), and the release page points them at the
files at the tag; a guarantee is in precise words (what is automated and what is
not, what was tested, what can be undone); the tone is factual. Data loss, a
planned stop and anything clients must do come first; the _Deprecated_ section is
always there.

### Cutting one

The decision and its options: [ADR 0075](docs/adr/0075-release-pull-request.md). A version
goes out after two acts: its pull request is merged, and then an approver of the
environment `release` says yes ([docs/DEVELOPMENT.md, _The release
approval_](docs/DEVELOPMENT.md#the-release-approval)).

CI's `compat` job has compared every pull request with the last release: its API
(oasdiff), its migrations, and its images running on the new schema (_Continuous
integration_). A release whose API breaks needs the number _Which number_ gives.

1. Read the release pull request, `chore(main): release 0.4.0`. A workflow
   (`.github/workflows/release-pull-request.yml`) keeps it open while `main` holds
   something to release, and rebuilds it at every push to `main`: the next number (_Which
   number_), and the changelog from the commits since the last release. Check:
   - that it is up to date: in the _Actions_ tab, _Release pull request_, _Run workflow_ on
     `main`. When that run is green, it lists everything it releases. If it is red, its
     message says when to try again. (After a merge it is updated only while GitHub's hourly
     requests last, so not always);
   - that it is one commit that changes four files, the number and nothing else. Anything
     more is refused after the merge;
   - the number, against _Which number_. To choose another, 1.0.0 for example, merge a
     commit whose message ends with the line `Release-As: 1.0.0` and which changes a file
     outside `docs/`, `tests/`, `.github/` and the demo folders: it is not read otherwise;
   - the changelog, the commits' own words. It is there to decide by; the release page has
     its own list (step 4);
   - the upgrade notes (_When to release_).

   Never push to its branch: the next update overwrites it. Undo: nothing to undo. Closed
   by hand, it is opened again at the next push to `main`.
2. Release it. Merge nothing else until the last point: each merge to `main` rebuilds the
   pull request, and its checks start over.
   - On the pull request, _Approve workflows to run_: GitHub holds back the checks of a pull
     request a workflow opened until someone with write access starts them. They take about
     17 minutes, and are red until the upgrade notes are complete.
   - Merge it (_Rebase and merge_) when they are green. That starts _Release tag_
     (`.github/workflows/release-tag.yml`), whose job `check` reads the number from the
     merged files and refuses a commit that is more than a release. Undo: take the number
     back (step 3).
   - In the _Actions_ tab, open that run, and only then read what changed under `.github/`
     since the last release, v0.3.0 here. Anyone with write access can have merged it, and it
     decides what runs beside the key. In a checkout, with the last release's tag in both lines:

     ```bash
     git fetch origin refs/heads/main:refs/remotes/origin/main refs/tags/v0.3.0:refs/tags/v0.3.0 &&
     git log -p --format=%H --text --no-textconv --no-renames --ignore-submodules=none \
       refs/tags/v0.3.0..refs/remotes/origin/main -- :/.github | cat -v | less
     ```

     It shows each commit, newest first, by its 40 characters and with all it changed there: the
     one that writes the number into `.github/release-please-manifest.json`, and any other. If
     that one is missing, stop. _Reject_ if a change is one you do not know or do not
     understand, above all in `.github/workflows/`, also when a later commit takes it back: its
     run can still be waiting. Keep a copy of these commands outside the repository, since
     whoever can merge can change this page. What remains: a harmful change that you read and
     take for a harmless one, a new commit of a pinned action for example.

     Not from the run's summary, nor from GitHub's comparison page. The merged commit writes the
     first, its links included. The second leaves out what is over 300 files, 250 commits or
     1 MB (v0.3.0 was over all three), and what a `.gitattributes` tells it to.
   - Now the run's summary can be believed: the version, the commit, and what was merged since
     the last release.
   - Then _Review deployments_, tick `release`, _Approve and
     deploy_. **This releases the version**: the job `tag` tags that commit, and the tag
     starts `release.yml`. Undo: none. A `v*` tag stays: GitHub refuses to move or delete it,
     for everyone (a ruleset of the repository).

   To say no, _Reject_ there, then take the number back (step 3). Without an answer the job
   fails after 30 days. Until the number has its tag or is taken back, no other release pull
   request is made.

   Where the environment is not set up, the run is green and tags nothing, and an admin of the
   repository tags the commit (_By hand_, below).
3. If a job fails, read its message first:

   | What happened | Do |
   | --- | --- |
   | a job failed for a passing reason (the registry, a token, GitHub's API, a flaky test) | _Re-run failed jobs_ on the run's page. It keeps the digests `build` pushed, so `promote` adds the tags that are missing and `notes` publishes the page, however far the first attempt got |
   | _Release tag_, job `check`: `Nothing is released: ...`, the merged commit is more or other than a release | take the number back (below) |
   | _Release tag_, job `tag` fails, and there is no tag | the message says why: the key is missing or was deleted, or the ruleset does not let deploy keys in ([docs/DEVELOPMENT.md, _The release approval_](docs/DEVELOPMENT.md#the-release-approval)). Correct it, _Re-run failed jobs_, approve again |
   | _Release pull request_, run by hand, fails: `GitHub allows ... more requests until ...` | run it again after that time; `main` and the last release are not concerned |
   | `version` fails: `The tag v0.2.0 is not v0.1.0, ...`, or the commit is not on `main` (a tag made by hand) | the number is spent (below) |
   | `ci` fails because of the code | the number is spent (below): fix the cause before the next one is merged |
   | `promote` fails: `<image>:v0.2.0 names sha256:..., this run built sha256:...`: the version was built twice. Nothing was changed | the release page exists: the release stands, leave the red run. No page: the number is spent |
   | `promote` fails: `<image>:latest names sha256:..., whose version is ...`: someone moved `latest` by hand. Nothing was changed | point `latest` at the newest release (below), then _Re-run failed jobs_ |
   | `promote` fails: `... someone else wrote it during this run` | find who writes to the packages, then _Re-run failed jobs_: it judges every tag again and ends in one of the rows above, or completes |
   | _Re-run failed jobs_ is no longer offered (30 days after the run) and there is no page | the number is spent |

   Never _Re-run all jobs_ once `promote` has started in any attempt: it builds again,
   a second build has other digests, and the number is spent. Never run v0.2.0's
   release again (run 48690279953, possible until about 2027-01-10): its older workflow
   moves `v0.2.0` and `latest` without a check.

   **Taking a number back.** In a checkout, for a v0.4.0 that was merged and has no tag:

   ```bash
   git fetch origin && git switch -c chore/take-back-v0.4.0 refs/remotes/origin/main
   git revert --no-commit "$(git log -1 --format=%H -- .github/release-please-manifest.json)"
   git commit -m "chore: v0.4.0 is taken back"
   ```

   Open a pull request with it. If the run of _Release tag_ still waits, _Reject_ it first:
   approved later, it would release the old commit. Once merged, the release pull request
   comes back with everything since the last release.

   **A spent number** has its tag, which stays, and was never published. Take it back too,
   list the tag, and name the next number:

   ```bash
   git fetch origin && git switch -c chore/v0.4.0-never-published refs/remotes/origin/main
   git revert --no-commit "$(git log -1 --format=%H -- .github/release-please-manifest.json)"
   echo "v0.4.0  # never published: <why>" >> .github/withdrawn_releases.txt
   git add .github/withdrawn_releases.txt
   git commit -m "chore: v0.4.0 was never published" -m "Release-As: 0.4.1"
   ```

   Once merged, the release pull request comes back as 0.4.1, `PREVIOUS_RELEASE` the last
   release that was published. Until the tag is listed, `compat` is red on every
   branch that contains the tagged commit: it takes the tag for the last release and
   finds no images for it. (A pre-release's tag blocks nothing: `compat` skips those.)

   **Pointing `latest` back.** On any machine with Docker, logged in to ghcr.io with a
   token that may write the packages, for `pulse` and again for `pulse-backup`:

   ```bash
   docker buildx imagetools create --tag ghcr.io/<owner>/pulse:latest ghcr.io/<owner>/pulse@sha256:<64 hex>
   ```

   The digest is the one `release-images.txt` gives, on the page of the newest release: that
   file cannot change, an image's tag can. It copies nothing. Undo: the same command with the
   digest the message showed.
4. Read the release page. Once `promote` has tagged the images, the job `notes`
   publishes it, in this order: _Before upgrading_ and _Highlights_ from the
   upgrade notes at the tag, _Images_ (the two digests `promote` tagged, as in the
   run's summary), _What is new since v<the last release>_ (the pull requests merged since
   `PREVIOUS_RELEASE`, listed by GitHub by their titles, so complete after a withdrawn
   release too) and _Deprecated_. The same
   digests are attached as the file `release-images.txt`:

   ```text
   version v0.2.0
   pulse ghcr.io/<owner>/pulse sha256:<64 hex>
   pulse-backup ghcr.io/<owner>/pulse-backup sha256:<64 hex>
   ```

   `notes` attaches it while the release is still a draft, then publishes the
   draft: immutable releases (a repository setting, on since 2026-12-16) lock the
   asset and the tag from then on; the title and text stay editable on GitHub. A
   pre-release (a `-` in the tag) is published as one, and never as the latest
   release. Run again, `notes` changes nothing on a published release and
   succeeds; it fails if that release lacks `release-images.txt` or names other
   digests. Such a release is not one to install: list it in
   `.github/withdrawn_releases.txt` and release the next version. Hosts read this
   file before they run anything of the release (`make verify-release`;
   [docs/DEPLOY.md](docs/DEPLOY.md), _Running one_, step 3), and refuse a release
   without it. Nothing to undo.

**A release candidate.** Merge a commit that ends with `Release-As: 0.4.0-rc.1` (step 1 says
which commits are read), then steps 1 to 4 as for any release. Afterwards take its release
commit back as for a spent number, without listing the tag, and with
`Release-As: 0.4.0` (or `0.4.0-rc.2`): the final release then lists everything since the last
full one.

**By hand**, when the release pull request does not work. First read what changed under
`.github/` (step 2; the new number is not there yet): the script below is in it, and runs with
your rights. Then, on a branch of `main`, with the tags fetched and Python 3:

```bash
python .github/release_files.py 0.4.0
git commit --all -m "chore(main): release 0.4.0"
```

It prints `0.4.0, after 0.3.0` and writes the four files that hold the number:
`config/settings.py`, `docs/openapi.yaml`, `orgs/releases.py` (`PREVIOUS_RELEASE`, the last
release not withdrawn: `migrate_all` refuses a database that never ran it) and
`.github/release-please-manifest.json`. Open a pull request with this commit alone. Undo:
close it. Once merged, _Release tag_ takes it like any other (step 2).

If that workflow does not work either, or its environment is not set up, an admin of the
repository tags the merged commit. Read what changed under `.github/` (step 2), and take
`<commit>` from there: the 40 characters above the change that writes 0.4.0 into
`.github/release-please-manifest.json`, whatever was merged after it. Fewer characters can be
somebody's tag.

```bash
git tag -a v0.4.0 -m "v0.4.0" <commit>
git push origin refs/tags/v0.4.0
```

Pushing the tag starts the release. Undo, before the push only: `git tag --delete v0.4.0`.
"Rebase and merge" gives the commits new hashes, so tag the commit on `main` and never the
branch's. Then close the release pull request if one is still open: it proposes what you just
released, and its text may say that the workflow failed.

Never move or reuse a tag: a published version would change under whoever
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
The release pull request reads the number from the commits' types: a marked break as above,
`feat` MINOR, and `fix`, `perf`, `revert` and `deps` PATCH; the other types make no release.
`deps` is an update of what Pulse ships: a runtime package, a base image or a Compose image.
Mark every change of the MAJOR row in its commit, as Conventional Commits do: `!`
after the type (`feat!:`, `fix(api)!:`) or a `BREAKING CHANGE:` footer saying what
the operator or the client has to do. CI's `compat` job fails a breaking API change
unless a commit since the last release is marked so while the version is still that
release's, or the version already went up that way (a version moved to a PATCH, or
from 1.0 a MINOR, allows no break, marked or not) ([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md), amended
2026-12-18).
Before 1.0.0 a break needs no notice, only the mark and its line in the upgrade notes;
from 1.0.0 on the number only signals a break, and the notice comes first (_API_,
_Compatibility_). A release that needs a planned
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

Rolling back the release that brought the time per hour (`monitors.0041`,
[ADR 0065](docs/adr/0065-reports-by-time.md), part 2): the previous version sums hours
up without it, and the next upgrade measures them from their raw checks, or estimates
those whose raw checks are gone.

One case fails under v0.2.0: `GET .../uptime` answers 500 for a monitor of any interval
whose last check is as old as the window asked for. The hourly row after that check
counts no check (`checks` 0), and v0.2.0 cannot read a window with only such rows. The
usual one is a monitor deleted before the rollback, which v0.2.0 lists and never checks.

| What answers 500 | When, after the monitor's last check |
| --- | --- |
| `?days=30`, `?days=90` | 30 days, 90 days |
| `?days=7`, the default | 7 days, only with `PULSE_RAW_CHECK_DAYS` below 7 |
| the organization's whole status page, if the monitor is public | 90 days |

It ends by itself when the window has passed those rows: after an hour for a monitor
checked every minute, after 24 hours for a daily one. Nothing is lost. To end it at once
on the status page, make the monitor private (`"is_public": false`); for one monitor's
uptime, ask for another window. Do not delete the monitor there: v0.2.0 deletes it for
good, with its history.

### First install, or upgrading from v0.1.0

[docs/DEPLOY.md](docs/DEPLOY.md#first-install-or-upgrading-from-v010), _First install, or upgrading from v0.1.0_.

Upgrading from v0.2.0: [docs/upgrade/from-v0.2.0.md](docs/upgrade/from-v0.2.0.md),
the next release's notes (_Releases_, _When to release_).

## Development

Moved to [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md): the git hooks, the
development stack, the image, continuous integration, the tests and mutation
testing. The job `compat` of continuous integration is still described here.

### Continuous integration

The job `compat` compares the commit with the last release
([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)): the newest tag
`vX.Y.Z` the commit contains, other than its own, from `v0.2.0` on (v0.1.0 has no
organizations), leaving out the tags in `.github/withdrawn_releases.txt` (releases
rolled back: _Releases_, _Rolling back_). Until such a tag exists, it says
`No release since v0.2.0 to stay compatible with: nothing to compare.` and skips the
rest, except the test of oasdiff's rules, which needs no release:

| Step | Runs |
| --- | --- |
| The last release (baseline) | `python .github/compat_baseline.py`: the tag, and whether a breaking change is allowed: a commit since the tag is marked breaking (`type!: ` or a `BREAKING CHANGE:` footer) while the version is still the tag's, or the version is on a new line (a new minor below 1.0, a new major from 1.0). The run's summary names the commit or the version that allowed it |
| The rules catch what README calls breaking (oasdiff) | `tests/test_compat_breaking.py` with the same binary: each kind of breaking change fails, each additive one and a deprecation with 90 days of notice pass; and the two files hold these rules and no other |
| API changes break no client (oasdiff) | `oasdiff breaking` (a pinned version, checked against its SHA-256) between the tag's `docs/openapi.yaml` and the commit's, with the rules of `.github/oasdiff.yaml` and `.github/oasdiff-levels.txt`: fails on what _Compatibility_ calls breaking and on what oasdiff cannot judge (its warnings), unless the first step allows it. Then `.github/compat_removals.py`: fails an operation removed before its `x-sunset` has passed or, from 1.0.0 on, without one (before that it warns; a path parameter renamed is the same operation), and, at any version, a field or parameter whose new or earlier `x-sunset` is less than 90 days ahead |
| New migrations keep the previous release working (script) | `check-migrations.py --since <tag>`: in each migration the tag lacks, a drop, a rename, a removed `uq_` constraint or a `NOT NULL` column without a database default fails unless marked `# contract:` |
| Release drill | `.github/compat_drill.sh`: the tag's image from ghcr.io (the job may read packages) seeds an empty database and runs; this commit's `migrate_all` runs under it; the old code answers again; this commit's image replaces it; then the tag's image again, whose `migrate_all` must apply nothing. Each phase ends with `.github/compat_smoke.py` (sign up, through `create_organization` and the owner invitation where sign-up answers 403 `signup_closed`, log in, with a second factor where the release has them, teams, monitors, check now, uptime, status page, a scheduled check of Pulse and one of the drill's catcher that are up, and, where the release has destinations, the alert of an incident that scheduled checks open, received by the drill's catcher, signed with its destination's secret). A migration in `PLANNED_STOPS` skips the old-code phases and adds a warning |

To run the drill on a machine, from the checkout's top, with ports 8000 and 8001 of
`127.0.0.1` free: put the `env:` block of `ci.yml`'s `compat` job (without the two
`OASDIFF_` lines) in a file outside the repository, here `/tmp/drill.env`, as
`NAME=value` lines, each value without its quotes (Docker would pass them on, and
Pulse refuses `"60"` as a number), and add a `PULSE_SECRETS_KEY` of its own, made as
the job's _Secrets key_ step does. Then:

```bash
docker network create pulse-drill
docker run --detach --name drill-postgres --network pulse-drill --network-alias postgres --env POSTGRES_DB=pulse --env POSTGRES_PASSWORD=postgres postgres:16
docker run --detach --name drill-redis --network pulse-drill --network-alias redis redis:7
docker build --tag pulse:head .
.github/compat_drill.sh ghcr.io/<owner>/pulse:v0.2.0 pulse:head /tmp/drill.env pulse-drill
```

The first image is the release to compare with. The drill's containers join the
network `pulse-drill`, where Pulse is `api` and the receiver of its alerts
`catcher`; the host's own network does not do, since a monitor there would check
Pulse on loopback. The drill removes its own containers; the rest goes with:

```bash
docker rm --force --volumes drill-postgres drill-redis
docker network rm pulse-drill
```

A second run needs an empty database again: remove both containers and start them
as above.

To run the job against another baseline, a tag or any commit, start the workflow
by hand on a branch: on GitHub, _Actions_, _CI_, _Run workflow_, the branch, and
the tag or commit in `baseline`. Only `compat` uses it; a commit has no published
image, so the job builds one from its source. Nothing to undo.

## Moved sections

Sections this README used to have, and where each one is now. Released code,
migrations and `.env` templates still name some of them.

| Section | Now in |
| --- | --- |
| _Everyday commands_ (the Compose commands) | [docs/DEVELOPMENT.md, _Everyday commands_](docs/DEVELOPMENT.md#everyday-commands) |
| _Shortcuts_ | the operator's targets: [docs/OPERATIONS.md, _Shortcuts_](docs/OPERATIONS.md#shortcuts); the development targets: [docs/DEVELOPMENT.md, _Shortcuts_](docs/DEVELOPMENT.md#shortcuts) |
| _API documentation_ (after changing an endpoint, adding one) | [docs/DEVELOPMENT.md, _Changing the API_](docs/DEVELOPMENT.md#changing-the-api) |
| _catcher: the alert inbox_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#catcher-the-alert-inbox) |
| _Watch it work_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#watch-it-work) |
| _flaky: a target you control_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#flaky-a-target-you-control) |
| _shop: a target with real dependencies_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#shop-a-target-with-real-dependencies) |
| _Networking_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#networking) |
| _Development_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) |
| _The image_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#the-image) |
| _Continuous integration_ (all but the job `compat`) | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#continuous-integration) |
| _Tests_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#tests) |
| _Mutation testing_ | [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#mutation-testing) |
| _Choosing N and M_ | [docs/CONFIGURATION.md](docs/CONFIGURATION.md#choosing-n-and-m) |
| _Configuration_ | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| _The secrets key_ | [docs/CONFIGURATION.md](docs/CONFIGURATION.md#the-secrets-key) |
| _Behind a TLS proxy_ | [docs/DEPLOY.md, _TLS in front of Pulse_](docs/DEPLOY.md#tls-in-front-of-pulse) |
| _Onboarding a customer organization_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#onboarding-a-customer-organization) |
| _Letting someone in during a password flood_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#letting-someone-in-during-a-password-flood) |
| _Resetting someone's second factor_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#resetting-someones-second-factor) |
| _Sending mail_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#sending-mail) |
| _Data retention_, with _Ended sessions, old account events and recovery proofs_, _Ended API keys_, _The purge_, _Invites_, _Audit entries and operator events_ and _Outgoing mail records_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#data-retention) |
| _What is recorded_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#what-is-recorded) |
| _Logs_, with _Following one request_ and _What is never logged_ | [docs/OPERATIONS.md](docs/OPERATIONS.md#logs) |
