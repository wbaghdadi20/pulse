# Pulse

Pulse is an uptime monitor and status page. It checks HTTP services on a schedule,
records every result, opens and resolves incidents, sends signed alerts to a webhook,
and serves a public status page. Each customer is an organization with its own
Postgres schema, and its API is under `/t/<slug>/`.

Built with Django, PostgreSQL, Celery, Redis and Docker Compose.

How it fits together: [ARCHITECTURE.md](ARCHITECTURE.md) (C4 diagrams, data model,
request and task flows, the main decisions). Why it is built this way:
[docs/adr/](docs/adr/). How it was attacked and fixed: [SECURITY.md](SECURITY.md).
How much load it takes and what limits it: [LOADTEST.md](LOADTEST.md).
How to bring the data back from a backup: [docs/RESTORE.md](docs/RESTORE.md).

## Prerequisites

- [Git](https://git-scm.com/)
- [Docker](https://docs.docker.com/get-docker/) with Docker Compose v2 (`docker compose version`)
- Python 3 (only to generate a secret key; the app itself runs in Docker)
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

4. Create the network Pulse shares with the services it monitors, then build the
   image and create the database tables. This starts Postgres and Redis too:

   ```bash
   docker network create pulse-targets
   docker compose run --rm api python manage.py migrate_all
   ```

   `migrate_all` migrates the shared schema (`public`), then the template schema
   new organizations are copied from, then every organization (_Database_).

   **A database from before organizations** (anything older than ticket 1) is
   recreated, not migrated: it holds no real users, and its monitors are in
   `public`, where no monitor table exists any more. This deletes all its data:

   ```bash
   docker compose down -v
   docker compose run --rm api python manage.py migrate_all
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

8. Sign up, which creates your account and your organization with you as its
   owner, and log in. Everything except `/health`, `/ready`, `/token/refresh` and
   an organization's status page needs the access token:

   ```bash
   curl -X POST localhost:8100/signup -H 'Content-Type: application/json' \
     -d '{"email": "you@example.com", "password": "a long passphrase", "organization_name": "My team", "slug": "my-team"}'
   ANSWER=$(curl -s -X POST localhost:8100/login -H 'Content-Type: application/json' \
     -d '{"email": "you@example.com", "password": "a long passphrase"}')
   TOKEN=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   REFRESH=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["refresh_token"])')
   ```

   `ANSWER` keeps the login's JSON; the two `python3` lines take the access token
   into `TOKEN` and the refresh token into `REFRESH`. The slug is in every URL of
   the organization and never changes: 3 to 40 lowercase letters, digits and
   single hyphens, starting with a letter. The examples below assume `$TOKEN` is
   set and use the organization `my-team`.

   The access token is valid for 15 minutes. Then refresh: the same three lines
   with `/token/refresh` and the refresh token instead of the password. It answers
   new tokens, and the old refresh token stops working, so `REFRESH` must be read
   again each time:

   ```bash
   ANSWER=$(curl -s -X POST localhost:8100/token/refresh -H 'Content-Type: application/json' \
     -d "{\"refresh_token\": \"$REFRESH\"}")
   TOKEN=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   REFRESH=$(echo "$ANSWER" | python3 -c 'import sys, json; print(json.load(sys.stdin)["refresh_token"])')
   ```

   The body is in double quotes so that the shell puts in `$REFRESH`; the `\"`
   are the JSON's own quotes. After 30 days, or a 401 from the refresh, log in
   again with the first block.

   Or, instead of this step and the next, `make seed` creates two development
   organizations, `acme` (with the `shop` monitors) and `globex`, each with an
   owner, an admin and a member (`owner@acme.test`, `admin@acme.test`,
   `member@acme.test`, the same for `globex`), and prints their passwords
   (_Shortcuts_). Logged in as `member@acme.test`, the monitor list is empty: the
   `shop` monitors are the owner's.

9. Add a monitor. This one checks `shop` every 10 seconds and is shown on the
   status page:

   ```bash
   curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"name": "shop", "url": "http://shop:8000/health", "timeout_s": 5, "interval_s": 10, "is_public": true}'
   ```

   `url` is the address as Pulse's containers see it, so the service name
   `shop`, not `localhost`. The fields and the other endpoints are under _API_.

10. Open the status page, which needs no login:

    ```bash
    curl -s localhost:8100/t/my-team/status | python3 -m json.tool
    ```

    `shop` is listed with `"state": "up"`. `uptime_percent` is `null` until the
    first check has run, and the page is cached for 15 seconds, so give it half
    a minute. In a browser, http://localhost:8100/t/my-team/status/live shows the same
    page and updates by itself.

11. Optional: watch it notice an outage. Stop `shop`, and about 30 seconds later
    (three failed checks) the status page says `"state": "down"` and a signed
    alert is in the alert inbox at http://localhost:8400/. Start it again, and
    after two passing checks the incident resolves and a second alert carries
    the downtime:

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
| `api`      | Django app            | http://localhost:8100                      |
| `postgres` | PostgreSQL 16         | `localhost:5433` (bound to 127.0.0.1 only) |
| `flaky`    | test target (FastAPI) | http://localhost:8200                      |
| `redis`    | Celery's queue (db 0), status page cache, check locks and rate limit counters (db 1) | not published |
| `worker`   | Celery worker: runs the scheduled checks and sends alerts | no port |
| `beat`     | Celery beat: the clock that queues due checks every 10 s  | no port |
| `catcher`  | alert inbox (FastAPI) | http://localhost:8400                      |
| `backup`   | dumps the database at 02:00 UTC into the `backups` volume (_Backups_) | no port |

Host ports 8100 / 8200 / 8400 / 5433 are used instead of 8000 / 5432 so Pulse can run
alongside other local stacks. The `shop` target is a separate Compose project
(`shop/compose.yaml`) on http://localhost:8300.

## Everyday commands

Typed in the repository's root folder. `{a|b|c}` means "one of these": type one
name, without the braces. `<...>` is something you fill in.

| Command                                              | What it does                                     |
| ---------------------------------------------------- | ------------------------------------------------ |
| `docker compose up --build -d --wait`                | Build and start everything in the background     |
| `docker compose ps`                                  | Show running services and their health           |
| `docker compose logs -f {api\|worker\|beat\|postgres\|redis\|catcher\|flaky\|backup}` | Follow one service's logs (Ctrl+C stops following). `api`: requests. `worker`: checks and alerts as they run |
| `docker compose exec {api\|worker\|beat} python manage.py <command>` | Run a Django management command inside a running container. The three run the same code, so any of them works |
| `docker compose restart {api\|worker\|beat\|postgres\|redis\|catcher\|flaky\|backup}` | Stop and start one service              |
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
[LOADTEST.md](LOADTEST.md). `make` alone lists the targets. A value is given as
`NAME=value` after the target.

| Shortcut | What it does |
| --- | --- |
| `make up` | Creates the `pulse-targets` network if it is missing, applies migrations, then builds and starts Pulse and `shop`. Needs `.env` (Quick start, steps 2 and 3) |
| `make down` | Stops Pulse and `shop`. Database data is kept |
| `make migrate` | `manage.py migrate_all` in the running `api` container: the shared schema `public`, then the template schema new organizations are copied from, then every organization, oldest first. It stops at the first schema that fails and names it |
| `make seed` | `manage.py seed_demo`: the organizations `acme` and `globex`, each with an owner, an admin and a member (`owner@acme.test`, `admin@acme.test`, `member@acme.test`, the same for `globex`; it prints their passwords), and the `shop` and `shop deep` monitors, public, in `acme`, assigned to its owner. Running it again adds nothing. Development only: the passwords are in the code, so it refuses to run unless `DJANGO_DEBUG` is `true` |
| `make test` | All tests, in parallel. One file: `make test ARGS=tests/monitors/test_retention.py` |
| `make openapi` | Writes `docs/openapi.yaml` from the code, after changing an endpoint (_API documentation_). Fails, naming the view, on any schema warning |
| `make end-sessions` | `manage.py end_sessions` in the running `api` container: ends every open session and prints how many. Everyone logs in again; there is no undo. After a leaked `PULSE_JWT_SECRET` has been changed (_API_, the login conventions), or a suspected theft of tokens. Run twice, the second ends nothing |
| `make logs SERVICE={api\|worker\|beat\|postgres\|redis\|catcher\|flaky\|backup}` | Follows one service's log. Without `SERVICE`, `api` |
| `make psql` | Opens `psql` on Pulse's database. Another one: `make psql DB=pulse_loadtest` |
| `make explain ORG=<slug> MONITOR=<id> DAYS={7\|30\|90}` | `EXPLAIN (ANALYZE, BUFFERS)` of the uptime query in that organization's schema (`ORG` defaults to `acme`): how Postgres runs it, how long it took and how many pages it read. On the data `seed_checks` adds to `acme`: `make explain ORG=acme MONITOR=<a seed-N id> DAYS=30`. On the load test's: `make explain DB=pulse_loadtest ORG=loadtest MONITOR=<id> DAYS=30` |
| `make status` | Prints `up` or `down` and the name of each monitor on `acme`'s status page. Another organization: `make status ORG=my-team` |
| `make rollup` | Queues the hourly roll-up of checks now (_Data retention_) |
| `make backup` | One dump of the whole database now, into the `backups` volume (_Backups_) |
| `make backups` | Lists the dumps, oldest first, with their time and size |
| `make backup-export DIR=<folder>` | Copies the dumps the folder lacks into it, each mode 0600 and owned by the folder's owner: the folder a copy elsewhere is made from |
| `make backup-import FILE=<path of a .dump>` | Copies one dump of this database from elsewhere into the `backups` volume, after a lost disk ([docs/RESTORE.md](docs/RESTORE.md), A2) |
| `make restore-check FILE=<dump>` | Restores a dump into a new database, `pulse_restore_check`, prints the rows of every table next to Pulse's, and drops it again. Pulse is not touched |
| `make restore FILE=<dump>`, `make restore-undo`, `make restore-done` | The whole database from a dump, with Pulse stopped: [docs/RESTORE.md](docs/RESTORE.md), A. **Undo: `make restore-undo`** until `make restore-done` |
| `make restore-tenant FILE=<dump> ORG=<slug>`, `make restore-tenant-undo ORG=<slug>` | One organization whose schema is gone, while Pulse runs: [docs/RESTORE.md](docs/RESTORE.md), B. **Undo: `make restore-tenant-undo ORG=<slug>`** |
| `make demo-ready` | Checks what an outage demo needs: Pulse, `worker` and `beat`, the three `shop` containers, the catcher, every monitor on `acme`'s status page up (`make seed` puts them there). Each line is `ok`, or `FAIL` with the command that fixes it |
| `make demo-break` | Stops `shop-redis`. The deep monitor on `shop` fails while the shallow one stays up (_shop_). **Undo: `make demo-fix`** |
| `make demo-fix` | Starts `shop-redis` again |
| `make demo-watch` | Follows the worker's log, showing only failed checks and alerts sent. Ctrl+C stops it |
| `make demo-alerts` | Lists the alerts the catcher received, newest first: time, event, monitor, downtime, start of the signature |
| `make loadtest-up`, `make loadtest-seed`, `make loadtest`, `make loadtest-down` | The load test, in that order: [LOADTEST.md](LOADTEST.md), _Running it_. The seed puts everything in one organization, `loadtest`, and the users call `/t/loadtest/...`. **`make loadtest-up` stops the checks until `make loadtest-down`** |

## API

Built with Django REST framework. Every endpoint is described, with its fields,
errors and examples, at http://localhost:8100/docs (_API documentation_ below).
The first seven endpoints of the table are public, and so are the docs. Every
other one needs `Authorization: Bearer <token>`: without a valid token it answers
401. Endpoints about the person or the process are at the root (`/signup`,
`/login`, `/token/refresh`, `/me/...`); the organization itself and everything about its monitors
are under `/t/<slug>/`, and run in that organization's schema. Every response carries an
`X-Request-ID` header (see _Logs_), and every answer is JSON except the live status
page.

**The response contract.** Every `/t/<slug>/` URL answers in this order:

1. A slug that does not exist: 404 for everyone, with a token or without.
2. The status API of an existing organization (`/t/<slug>/status`,
   `/t/<slug>/status/live`): 200, no token needed (`OPTIONS /t/<slug>/status`, the
   browser's preflight, is a 204).
3. Any other endpoint with no token or an invalid one: 401.
4. A valid token that is not an active member of the organization: 404.
5. A member whose role does not allow the action: 403
   `{"detail": "Your role in this organization does not allow this.", "code": "role_not_allowed"}`
   (Roles, below), before the body is read and before a recent password is asked for.

The 404s of rows 1 and 4 are the same answer, `{"detail": "Not found."}`, with the
same headers: a non-member cannot tell an organization they are not in from one
that does not exist. Slugs are not secret, though: every organization's status
page is public. Inside the organization, a monitor your role does not let you see
(for a member, any monitor not assigned to them) is a 404 too, the same as an id
never used. `tests/orgs/test_every_route.py` calls
every route with every method it allows as a member, as a member of another
organization and as a person in no organization; a new endpoint fails it until it
has a case there.

| Method + URL                                | Does                                              | Success | Errors        |
| ------------------------------------------- | ------------------------------------------------- | ------- | ------------- |
| `GET /health`                               | liveness: the process answers                     | 200     |               |
| `GET /ready`                                | readiness: Postgres and Redis answer too          | 200     | 503           |
| `GET /t/<slug>/status`                      | the organization's public status page: state, 90-day uptime, p95, latest incidents of its public monitors. CORS for its `status_origins` (_Status page_) | 200 | 404 |
| `GET /t/<slug>/status/live`                 | the status page as HTML, for a browser: updates by itself | 200 | 404       |
| `POST /signup`                              | create an account and its organization: `email`, `password`, `organization_name`, `slug`. Answers the account and `organization` (`slug`, `name`, `role`) | 201 | 400, 409, 429, 503 |
| `POST /login`                               | exchange `email` and `password` for an access token and a refresh token: a session of 30 days | 200 | 400, 401, 429 |
| `POST /token/refresh`                       | exchange a refresh token, once, for new tokens of the same session. No access token needed | 200 | 400, 401, 429 |
| `POST /reauth`                              | confirm your `password`: an access token of this session that allows, for 5 minutes, the actions that need a recent password. `{"access_token", "token_type", "expires_in"}` | 200 | 400, 401, 403, 429 |
| `POST /logout`                              | end this session: its access and refresh tokens stop working | 204 | 401 |
| `POST /logout/all`                          | end every session of yours, this one included. Needs a recent password | 204 | 401, 403 |
| `GET /me/sessions`                          | your open sessions, most recently used first: `[{"id", "label", "created_at", "last_used_at", "expires_at", "current"}]`. Not paginated | 200 | 401 |
| `DELETE /me/sessions/<id>`                  | end one of your sessions, the current one too. Another than the current one needs a recent password | 204 | 401, 403, 404 |
| `GET /me/activity?limit&offset`             | what happened to your account, newest first: `{"count", "next", "previous", "results": [{"action", "address", "request_id", "at"}]}` (paginated) | 200 | 401 |
| `GET /me/organizations`                     | the organizations you are a member of, by name: `[{"slug", "name", "role"}]`, `[]` for none. Not paginated | 200 | 401 |
| `GET /t/<slug>/`                            | your organization: `slug`, `name`, your `role`, `created_at`, `status_origins` | 200 | 404 |
| `PATCH /t/<slug>/`                          | replace `status_origins`, the websites whose pages may read the status API (_Status page_). Owner and admins; a member gets 403. `slug` and `name` cannot change | 200 | 400, 403, 404 |
| `POST /t/<slug>/monitors/`                  | create a monitor                                  | 201     | 400, 409      |
| `GET /t/<slug>/monitors/?limit&offset` or `?after` | list the monitors you may see (paginated): all of them for an owner or admin, yours for a member. Each has `assignee`, `{"id", "email"}` or null | 200 | 400 |
| `GET /t/<slug>/monitors/<id>/`              | get one monitor                                   | 200     | 404           |
| `PATCH /t/<slug>/monitors/<id>/`            | change some fields (incl. `maintenance_until`)    | 200     | 400, 404, 409 |
| `DELETE /t/<slug>/monitors/<id>/`           | delete a monitor                                  | 204     | 404           |
| `POST /t/<slug>/monitors/<id>/check/`       | call the monitor's URL once and record the result | 200     | 404           |
| `GET /t/<slug>/monitors/<id>/uptime/?days=7\|30\|90` | uptime %, p95 latency and check count             | 200     | 400, 404      |
| `POST /t/<slug>/monitors/<id>/incidents/`   | open an incident by hand                          | 201     | 404, 409      |
| `GET /schema`                               | the OpenAPI schema, YAML; `?format=json` for JSON. Public | 200 | 429      |
| `GET /docs`                                 | the API's docs, Swagger UI: try calls from the page. Public | 200 | 429   |
| `GET /redoc`                                | the same docs, ReDoc: one long page. Public       | 200     | 429           |

Example:

```bash
curl -X POST http://localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "httpbin", "url": "https://httpbin.org/get", "timeout_s": 5, "interval_s": 30}'
```

Conventions:

- **Login** returns `{"access_token": ..., "token_type": "Bearer", "expires_in": 900,
  "refresh_token": ..., "refresh_expires_in": 2592000}`, with `Cache-Control:
  no-store`. A wrong password and an unknown email get the same 401. The ticket's
  FastAPI dependency `get_current_user` is, in DRF, an authentication class
  (`accounts.authentication.JWTAuthentication`) plus `IsAuthenticated` as the
  default permission. [ADR 0013](docs/adr/0013-authentication.md).
- **A login is a session of 30 days.** The access token lasts 15 minutes
  (`PULSE_JWT_TTL_SECONDS`). Before it expires, `POST /token/refresh` with
  `{"refresh_token": ...}` answers the same body with new tokens, and the refresh
  token sent stops working. The session ends 30 days after the login however often
  it is refreshed; `refresh_expires_in` counts down to it. Then log in again.
  Every request checks the session, so an ended one answers 401 at once.
  [ADR 0030](docs/adr/0030-sessions.md).
- **Refresh one at a time, and keep only the newest refresh token.** A refresh
  token sent a second time ends its session (it is taken for a stolen copy), and
  every token of that session then answers 401. So does a client that refreshes
  twice at once, or that loses a refresh's answer and tries again with the old
  token: it must log in again. Every 401 of `/token/refresh` is the same
  `{"detail": "Invalid or expired refresh token."}`.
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
  minutes: so far `POST /logout/all` and ending another of your sessions; later,
  deleting an organization or changing its members. A password login allows them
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
  sessions), each with the address and the request id, whichever organization
  you were in. An email without an account records nothing. Any token of yours
  can read it, so someone holding a stolen session sees your addresses until you
  end it.
- **At most 10 sessions a person.** An 11th login ends the session unused longest
  (the oldest `last_used_at`, which a login and a refresh set), rather than being
  refused. Its tokens then answer 401, and the api logs
  `session ended by the limit of 10` at INFO with the user id and session id.
  [ADR 0030](docs/adr/0030-sessions.md).
- **`make end-sessions`** ends every open session at once and prints how many.
  Every token of those sessions answers 401 from its next request, and everyone
  logs in again. No account event is written: those record what a person did; the
  api's log has a WARNING with the count. Run twice, the second ends nothing.
  **If `PULSE_JWT_SECRET` leaked, change it first**: with the old secret anyone
  can sign an access token for a session whose id they have seen, and only a new
  secret stops that. Then run `make end-sessions` to end the sessions themselves:
  a secret rarely leaks alone, so tokens may have been taken too. Run it alone
  after a suspected theft of refresh tokens.
- **Organizations.** Signing up creates an organization with you as its owner.
  Its slug is in every URL of the organization and never changes. One account
  can be a member of several organizations, with a different role in each.
  [ADR 0026](docs/adr/0026-schema-per-tenant.md).
- **Roles.** Each member of an organization is its `owner` (exactly one), an
  `admin` or a `member`. The role is read from the database on every request,
  never from the token: a change applies from the next request.
  `orgs/policy.py` holds the whole table; an action a role may not do is a 403
  `role_not_allowed`, a monitor it may not see a 404.
  [ADR 0031](docs/adr/0031-roles.md).

  | Who may | owner | admin | member |
  | --- | --- | --- | --- |
  | see, change, check, delete every monitor, unassigned ones included | yes | yes | only those assigned to them |
  | create a monitor (assigned to themselves) | yes | yes | yes |
  | change `status_origins` | yes | yes | no |
  | assign monitors, see the member list, invite or remove members (to come) | yes | yes | no; a member may release a monitor assigned to them |
  | invite, promote, demote or remove admins, transfer ownership, delete or restore the organization (to come) | yes | no | no |

  Only the owner makes or removes admins: an admin who could would make a new
  admin in two steps, an invite and a promotion.
- **A monitor belongs to its organization and is assigned to whoever created
  it**, whatever their role. The assignee is the caller's membership, from the
  token, never from the body; answers show it as `assignee`. Names are unique in
  the organization: a name a colleague uses is a 409 that does not say whose.
  [ADR 0014](docs/adr/0014-ownership.md).
- **`is_public`** (default `false`) puts a monitor on its organization's status page.
- **`timeout_s` must be less than `interval_s`.** A PATCH of one is compared with
  the stored other. Otherwise the answer is a 400, under `timeout_s` whichever was
  sent: `{"timeout_s": ["Must be less than interval_s (10 s)."]}`.
  [ADR 0008](docs/adr/0008-one-check-per-interval.md).
- **`interval_s` is 10 to 86,400 s (24 hours).** Above that the answer is a 400 on
  `interval_s`, `{"interval_s": ["Ensure this value is less than or equal to 86400."]}`,
  together with any other field's error. A longer interval is more often a mistake
  in units (600000 for 600) than a wish: an outage would be noticed after three of
  them (_Choosing N and M_).
- **Monitor URLs must be on a public address.** A host that resolves to a private,
  loopback, link-local or otherwise internal address is refused with a 400 when
  the monitor is created or edited, and a check of one that turns internal later
  records `blocked`. Your own targets are the exception, by name:
  `PULSE_ALLOWED_PRIVATE_HOSTS`. Redirects are not followed: a 3xx is the result.
  [ADR 0015](docs/adr/0015-ssrf-guard.md).
- **Rate limits** are per client address and per clock minute: 60 requests on the
  API, 5 on `/login`, `/reauth` and `/signup` together. And for wrong passwords:
  after 10 in a minute on `/login` for one email, from any number of addresses,
  every login on it, the right password too, is a 429 until the minute ends;
  after 10 on `/reauth` for one session, that session's `/reauth` is. Nothing
  outlives the minute: the owner gets in a minute after the failures stop, and
  their open sessions keep working and can still confirm the password. Over a
  limit is a 429 with `Retry-After`. `/health` and the status page are not limited. One
  count per client, however many organizations it calls.
  [ADR 0016](docs/adr/0016-rate-limiting.md).

- **Invalid input returns 400** with one message per field. That is DRF's
  convention (FastAPI uses 422).
- **Errors are JSON**, whatever the `Accept` header asks for: `{"detail": ...}`,
  or one message per field for a 400. That includes what Django answers before
  or after DRF: an unknown path (404 `{"detail": "Not found."}`), an unhandled
  error (500 `{"detail": "Server error."}`, its traceback only in the log), a host
  not in `DJANGO_ALLOWED_HOSTS` (400), a refused CSRF token (403). There is no
  browsable API: it answered browsers in HTML and cannot send a Bearer token.
  With `DJANGO_DEBUG=true` (development), three answers are Django's HTML debug
  pages instead: an unknown path (404, with the URL list), a refused request such
  as a host not allowed (400) and an unhandled error (500), both with the
  traceback. An unknown slug's 404 and a refused CSRF token's 403 are JSON either
  way. [ADR 0002](docs/adr/0002-layering.md).
- **URLs end with a slash** (`/t/<slug>/monitors/`), the Django convention. A `POST` without
  the slash fails, because Django can't redirect a `POST` and keep its body.
- **Pagination** uses `?limit=` (default 20, max 100) and `?offset=`. The response is
  `{"count": <total>, "next": <url>, "previous": <url>, "results": [...]}`.
- **Keyset pagination** is the alternative: `?after=<last id seen>` (`0` to start)
  returns `{"next": <url>, "results": [...]}`, ordered by id. Follow `next` until
  it is `null`. It is the better choice when the list is long or changing:
  `OFFSET 499000` on a 500,000-row table reads 499,020 rows (68 ms) where
  `WHERE id > 499000` reads 20 (0.07 ms), there is no `COUNT(*)`, and a row
  deleted between two requests cannot make the next page skip one. Offset is the
  better choice when a client needs the total or wants to jump to a page.
  [ADR 0011](docs/adr/0011-keyset-pagination.md).
- **"Check now" always returns 200.** A target that is down is a result, not an
  error in Pulse. `error_type` is one of `timeout`, `connection_refused`, `dns`,
  `wrong_status`, `assertion_failed`, `blocked` (the host is on an internal
  address), or `error` (anything else, e.g. a TLS failure).
  `timeout` covers both a target that goes silent and one that keeps sending but
  has not finished within `timeout_s` in total
  ([ADR 0010](docs/adr/0010-check-deadline.md)).
- **JSON assertions** (optional field `assertions`): `{"<key>": "<expected value>"}`.
  When set, the check sends `Accept: application/json`, ignores the status code and
  passes only if every listed key has its expected value; otherwise `error_type` is
  `assertion_failed`. Built for deep health checks that answer 500 because of a
  component nobody cares about (see _shop_ below). Only flat string values, at
  most 20 keys.

### API documentation

Pulse describes its own API, generated from the code
([ADR 0028](docs/adr/0028-api-documentation.md)):

| URL | What |
| --- | --- |
| http://localhost:8100/docs | Swagger UI: every endpoint, its fields and limits, its errors and examples, and a form to try it |
| http://localhost:8100/redoc | ReDoc: the same, as one page to read and search |
| http://localhost:8100/schema | the OpenAPI 3 schema itself, YAML. `?format=json` gives JSON |
| `docs/openapi.yaml` | the same schema, committed: every API change shows in a pull request's diff |

The three pages need no token: they describe routes and shapes, never data. They
count against the rate limit, like the rest of the API. Every file they load is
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

It runs `docker compose exec api python manage.py spectacular --file docs/openapi.yaml --validate --fail-on-warn`:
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

Not in the schema, and named in its description: `/t/<slug>/status/live` (an HTML
page), the status API's `OPTIONS` preflight, `HEAD` and `OPTIONS` in general, and
the three docs routes. The body of the alerts Pulse sends to receivers is described
in _Alerts_ below, not in the schema.

### Incidents and flap protection

Every check result feeds a small state machine (`monitors/incidents.py`):

- No open incident and the last **N** checks all failed → open an incident.
- Open incident and the last **M** checks all passed → resolve it.
- Anything else (a single failed check between successes, not enough checks yet)
  → nothing. Networks blip; alerting on every blip trains people to ignore alerts.
- A monitor never has two open incidents of the same kind: the state machine won't
  ask for one, and the database forbids it anyway (see _Rules the database enforces_).
  Incidents carry a `kind`; `availability` is the only one so far, and the only one
  the state machine opens.

N and M are settings: `PULSE_FAIL_THRESHOLD` (default 3) and `PULSE_OK_THRESHOLD`
(default 2). The decision function is pure (no Django, no database) and takes the
recent results plus the current state; `services.evaluate_incidents()` loads those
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
`manage.py check`, `migrate` and `runserver`, so a bad `.env` fails at startup
instead of silently muting a monitor. To detect slower, raise `interval_s` instead,
up to 86,400 s.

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

### Which endpoints are idempotent

Idempotent means calling it twice leaves the system in the same state as calling it once.

These paths are under `/t/<slug>/`.

| Endpoint                     | Idempotent? | Why                                                                                                                                                                        |
| ---------------------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET` (all)                  | yes         | reads only, changes nothing                                                                                                                                                |
| `PATCH /monitors/<id>/`      | yes         | it sets fields to values; setting `timeout_s` to 10 twice still leaves 10                                                                                                  |
| `PATCH /` (the organization) | yes         | it replaces `status_origins` with the list sent                                                                                                                            |
| `DELETE /monitors/<id>/`     | yes         | after the first call the monitor is gone, and a second call changes nothing. The _response_ differs (204, then 404), but idempotency is about the effect, not the response |
| `POST /monitors/`            | no          | each call tries to create a new monitor (the second one gets 409 only because names are unique)                                                                            |
| `POST /monitors/<id>/check/` | no          | each call makes a new request to the target and records a new result                                                                                                       |

## Database

Postgres, through the Django ORM, with one schema per organization
([ADR 0026](docs/adr/0026-schema-per-tenant.md)). `public` holds what is shared:
`users`, `organizations` and `memberships` (who is in which organization, with
which role: `owner`, `admin` or `member`, one owner per organization). Each
organization's schema, `org_` and its slug with `_` for `-` (`org_my_team`), holds
its `monitors`, `checks` (one row per check result), `check_hours`, `incidents`
(one row per outage; `resolved_at` is empty while it's open) and `alerts`. A new
organization's schema is a copy of `tenant_template`, which `migrate_all` keeps
migrated.

In `psql`, an organization's tables are found once its schema is on the search
path: `SET search_path TO org_my_team;` (`\dn` lists the schemas). The SQL below
assumes it.

| Command (prefix with `docker compose exec api`) | What it does                                                                                                  |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `python manage.py migrate_all`                  | apply all migrations: `public`, then the template, then every organization (on an empty database: creates every table and index) |
| `python manage.py makemigrations`               | generate a migration after changing `models.py`                                                               |
| `python manage.py sqlmigrate monitors 0002`     | show the SQL a migration will run                                                                             |
| `python manage.py seed_checks`                  | insert 500,000 fake checks for 10 `seed-N` monitors, assigned to nobody, over the last 90 days, in `acme` (`--org`, `--count`, `--monitors` to change). The organization must exist: `make seed` first |

Change the schema only through migrations, never by hand in `psql`, so every
database ends up identical.

Open a SQL shell: `docker compose exec postgres psql -U <user> <db>`.

## Backups

The `backup` service dumps the whole database with `pg_dump --format=custom` at
02:00 UTC, then every `PULSE_BACKUP_INTERVAL_HOURS` (24), while Pulse runs, and
keeps `PULSE_BACKUP_KEEP_DAYS` (7) of dumps
([ADR 0029](docs/adr/0029-backups.md)). Its image is built from `postgres:16`, the
same major version as `postgres`, so its `pg_dump` and `pg_restore` match the
server. How to restore: [docs/RESTORE.md](docs/RESTORE.md).

- **What can be lost.** Everything written since the last dump: up to one interval,
  a day by default. A shorter interval loses less and dumps more often.
- **Where the dumps are.** In the `backups` volume, mounted only by `backup`, each
  named by its UTC start time (`pulse-20261125T020000Z.dump`), mode 0600 in a
  directory only the service's user can open: a dump holds every organization's
  data and every password hash. The keys in `.env` (`PULSE_JWT_SECRET`,
  `DJANGO_SECRET_KEY`, `PULSE_WEBHOOK_SECRET`) are never in a dump; keep a copy of
  them apart from the dumps.
- **Locally the copy is on the same disk** as the database, so a lost disk takes
  both. In production, a second copy is kept somewhere else: after each dump,
  `make backup-export DIR=<folder>` copies the new ones into a folder that the
  host's own backup sends to another machine or region (an object store, a backup
  host), kept with the same care as the database. `make backup-import` brings one
  back.
- **A dump** is written under a temporary name and renamed when complete, so a
  file named `.dump` is always whole. Older dumps are removed only after a newer
  one succeeded, and the newest is never removed. A failed dump is logged at
  `ERROR` with its reason, its partial file removed, the last good one kept, and
  it is tried again every 15 minutes until the next slot. One line per
  dump: its file, size and duration. If the service was not running at a slot (a
  laptop asleep at 02:00), it dumps when it starts.
- **What a dump costs.** It reads every table, so it takes as long as the data
  takes to read: 0.7 s for 8 MB (500,000 checks) on a laptop, and `make
  restore-check` of that dump 2.3 s. Requests, checks and signups go on during it.
- **Locks.** A dump holds a share lock on every table and sequence until it ends:
  12 per organization (its 6 tables and their 6 sequences) and 189 more, 213
  with two organizations. Postgres has `max_locks_per_transaction` times
  `max_connections` lock slots for the whole server, 6,400 by default, about 500
  organizations. `compose.yaml` runs `postgres` with
  `max_locks_per_transaction=512`: 51,200 slots, about 4,200 organizations, for
  20 MB of shared memory. Every session's locks share those slots, so raise it well
  before a dump's count (12 per organization, plus 189) nears them; the new value
  takes effect when `postgres` restarts.
- **What waits on a dump.** Only a migration that changes a table, and everything
  queued behind it on that table. So `migrate_all` gives up on a lock after 5 s
  (`MIGRATE_LOCK_TIMEOUT_MS`), naming the schema it was migrating, and is run again
  after the dump; the hourly roll-up gives up on an organization after 1 s
  (`ROLL_UP_LOCK_TIMEOUT_MS`), logs it at `WARNING` with its slug, and the next hour
  catches it up.
- **What is dumped.** Pulse's database (`POSTGRES_DB`): `public`, the template and
  every organization's schema. Not `pulse_loadtest`, and not the test databases.

### Uptime query and its index

`GET /t/<slug>/monitors/<id>/uptime/` runs a single aggregate query; no check rows are
loaded into Python. This is the SQL the ORM generates (`<since>` = now − days):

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

That remaining time is what the load test on D10 ran into. The index now also
carries `ok` and `latency_ms` (`INCLUDE`, migration `0011`), the only two columns
the query aggregates, so Postgres answers it from the index without visiting the
table: an index-only scan. On 4.7 million checks, 30 days of one monitor went from
about 8,200 pages read and 50 ms to about 50 pages and 1.5 ms. The measurements
are in [LOADTEST.md](LOADTEST.md), the alternatives in
[ADR 0022](docs/adr/0022-uptime-covering-index.md).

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
keep ten. [ADR 0012](docs/adr/0012-latest-check-without-n-plus-one.md). Each
monitor's `assignee` (its membership and that person's email, both in `public`)
comes in the same statement too, joined with `select_related`: the list is 4
queries for 1 monitor and for 20 (`tests/monitors/test_roles.py`).

### Rules the database enforces

| Rule                          | Constraint                                                                               | Violation → API |
| ----------------------------- | ---------------------------------------------------------------------------------------- | --------------- |
| Monitor names are unique in an organization | `uq_monitor_name` (unique on `name`, in each organization's schema)        | 409             |
| A monitor's `timeout_s` is less than its `interval_s` | `ck_monitor_timeout_below_interval` (check)                      | 400             |
| A monitor's `interval_s` is at most 86,400 | `ck_monitor_interval_at_most_day` (check), also a validator: the API answers 400 before Postgres sees it | 500, a bug      |
| One organization per slug     | `uq_organization_slug`, `uq_organization_schema_name` (unique)                           | 409             |
| One account per email         | `uq_user_email` (unique), `ck_user_email_lowercase` (check)                              | 409             |
| One owner per organization    | `uq_membership_one_owner`: partial unique index on `(organization_id)` `WHERE role = 'owner'` | no API call makes a second owner; it would be a 500, a bug |
| A role is `owner`, `admin` or `member` | `ck_membership_role` (check)                                                    | no API call sets another; a 500, a bug |
| One open incident per monitor and kind | `uq_one_open_incident_per_kind`: partial unique index on `(monitor_id, kind)` `WHERE resolved_at IS NULL` | 409             |

The code never asks "is the name free?" or "is an incident already open?" before
inserting. Two requests at the same moment could both get "yes" and both insert.
It inserts and lets Postgres decide. The `IntegrityError` is mapped to a 409, or a
400 for the timeout rule, by the constraint's name, inside `transaction.atomic()` (a
savepoint) so the failure doesn't break a surrounding transaction.

Two `psql` sessions, B starting while A's transaction is still open:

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
beat ──every 10 s──▶ redis ──▶ worker: enqueue_due_checks(), in each organization's schema in turn
                                  │  claim: SELECT id FROM monitors WHERE next_check_at <= now()
                                  │         FOR UPDATE SKIP LOCKED, then next_check_at = now() + interval_s
                                  └─▶ redis ──▶ worker: run_check(monitor_id)  (one message per claimed monitor)
                                                   │  lock:<schema>:monitor:<id> in redis, skip if another worker holds it
                                                   └─▶ services.check_monitor(): the same code as "check now"
                                                         saves the check, stamps last_checked_at,
                                                         opens / resolves incidents
```

- **beat** is the clock. It never runs tasks; it puts one message on the queue
  every 10 seconds. Run exactly one: two beats queue everything twice.
- **worker** processes run the tasks. Arguments cross Redis as JSON, so tasks take
  ids and load the row fresh. A monitor deleted between tick and pop is logged and
  skipped, not an error.
- `monitors/tasks.py` holds the tasks; they are thin wrappers around
  `monitors/services.py`, so the API and the scheduler share one code path.
- Beat looks every 10 s, so a monitor is checked at the first tick after its slot.
  Slots stay on a fixed grid (previous slot + `interval_s`), so a 10 s monitor is
  checked every 10 s, not "10 s after the scheduler last got to it".

### Alerts

When an incident opens or resolves, Pulse POSTs a signed JSON webhook to the
catcher. The design is built around one fact: **a task can run twice** (a retry
after a timeout where the first attempt did get through, or the same event queued
twice). Three layers make that harmless:

1. **One row per event.** `alerts` has a unique constraint on `(incident_id, kind)`
   with kind `opened` or `resolved`. Recording the event twice is a no-op at the
   database, so an incident can never produce two "opened" alerts.
2. **The task checks before sending.** `send_alert(alert_id)` loads the row and
   stops if its status is no longer `pending`. Running it twice sends once.
3. **The receiver stores each alert once.** When an attempt times out, Pulse cannot
   tell a request that was lost from an answer that was lost, so it sends again:
   delivery is at-least-once. Every attempt carries the same `organization` and
   `alert_id` inside the signed body, and the catcher answers a pair it already
   stored with 200 without storing it again. Both, because each organization counts
   its alerts from 1: Acme's alert 1 and Globex's alert 1 are two alerts.

The row is inserted in the same transaction as the incident change, and the task is
queued once that transaction commits (`orgs.tenancy.on_commit`), so a worker can
never pick up a message for a row that isn't visible yet. The message names the
organization's schema, and the worker sends the alert from there.

**Retries.** The receiver being unreachable, timing out or answering non-2xx is a
task failure: `send_alert` retries with exponential backoff and jitter (attempt *n*
waits between 2ⁿ and 2ⁿ⁺¹ seconds, so alerts that failed together don't retry
together), `PULSE_ALERT_MAX_ATTEMPTS` attempts in all (default 5), counting each attempt in `alerts.attempts` before the
request so a crash mid-request still counts. After the last failure the row is
marked `failed`; nothing stays `pending` forever. A *monitored target* being down is never a task
failure: `run_check` records the result and finishes normally, so it is never
retried and uptime numbers stay honest.

**Signing.** The payload is serialised once (`json.dumps` with sorted keys and
compact separators), signed with HMAC-SHA256 over the shared `PULSE_WEBHOOK_SECRET`,
and those exact bytes are sent with the hex digest in `X-Pulse-Signature`. The
catcher recomputes the digest over the raw body it received and compares with
`hmac.compare_digest`, which takes the same time whichever byte differs, so the
signature can't be guessed one character at a time. A wrong or missing signature
is a 401 and nothing is stored.

Payload, for example:

```json
{"organization": "acme", "alert_id": 52, "event": "incident.resolved", "monitor": "flaky",
 "monitor_id": 15, "incident_id": 37, "incident_kind": "availability",
 "cause": "3 failed checks in a row", "opened_at": "2026-11-10T03:18:42Z",
 "resolved_at": "2026-11-10T03:19:22Z", "downtime_seconds": 39}
```

`organization` is the slug of the organization the alert is from, as in its URLs
(`acme-eu`, not the schema name `org_acme_eu`). `alert_id`, `monitor_id` and
`incident_id` are counted per organization.

### Maintenance windows

A planned deploy is not an outage. `PATCH /t/<slug>/monitors/<id>/` with
`{"maintenance_until": "<ISO datetime in the future>"}` puts a monitor in
maintenance until then; `null` ends it now. While it lasts, checks still run and are
saved (uptime stays honest), but the state machine is skipped: no incident opens or
resolves and no alert is sent. The first check after the window judges normally, so
a service that is still down when the window ends gets its incident then. Opening an
incident by hand is not affected.

### catcher: the alert inbox

`catcher/` is a tiny FastAPI app standing in for Slack or PagerDuty. `POST /webhook`
verifies the signature and stores the alert; `GET /` (http://localhost:8400/) lists
everything received, newest first. An `organization` and `alert_id` pair it has
already stored is answered 200 and not stored again. A payload whose
`organization` is not a string, or whose `alert_id` is not an integer (`1`; not
`1.0`, `"1"` or `true`), is stored every time. Memory only:
restarting it empties the inbox and forgets the pairs.

### Watch it work

```bash
docker compose logs -f worker                                   # one terminal
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "500"}'
# ~1 min later: three failed checks, an incident opens, "alert N sent: opened" in the log
curl -s localhost:8400/ | python -m json.tool | head -30       # the signed alert
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "ok"}'
# ~40 s later: two passing checks, the incident resolves, a second alert with downtime_seconds
docker compose stop catcher                                     # now break the receiver
curl -X POST localhost:8200/mode -H 'Content-Type: application/json' -d '{"mode": "500"}'
# the worker log shows five attempts with growing, jittered delays, then "failed after 5 attempts"
docker compose start catcher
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
  starts with `SET lock:<schema>:monitor:<id> <token> NX EX 90` and skips if the
  key exists. Ids repeat across organizations, so the key names the schema.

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
docker compose exec redis redis-cli -n 1 ttl lock:org_my_team:monitor:<id>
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
with `is_public` set, whoever it is assigned to, it returns `state` (`down` while an incident is open, otherwise `up`),
`uptime_percent` and `p95_latency_ms` over the last 90 days, and its three latest
incidents. It never returns a monitor's URL or assignee, and a private monitor is
not on it at all.

```bash
curl -s localhost:8100/t/my-team/status | python -m json.tool
```

The page takes at most seven queries whatever the number of monitors, and they
add up 90 days of checks. So it is cached in Redis under `status:page`, one per
organization (the key starts with its schema), for
`PULSE_STATUS_CACHE_SECONDS` (default 15): a request returns the cached page if
there is one, otherwise builds it, stores it and returns it. When an incident
opens or resolves the key is deleted, so the next visitor sees the change at
once instead of up to 15 s later. Options and trade-offs:
[ADR 0009](docs/adr/0009-status-page-cache.md).

```bash
docker compose exec redis redis-cli -n 1 ttl org_my_team::1:status:page   # the schema, then Django's ":1:"
```

### The live page

http://localhost:8100/t/my-team/status/live is the same page for a browser. It asks
`/t/my-team/status` every 5 seconds and redraws when something changed, so an incident
shows up, and clears, with nobody refreshing.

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

### On your own site: `status_origins` and CORS

The status API has three kinds of client: the live page above, served by Pulse
itself; programs such as curl or another server, which read it as they like; and
a page on a customer's own site, say `https://acme.com`, whose script calls
`/t/acme/status`. A browser hands the answer to that script only if Pulse says
`https://acme.com` may read it, in `Access-Control-Allow-Origin`: that is CORS. Each
organization lists those websites in `status_origins`, empty at first:

```bash
curl -X PATCH localhost:8100/t/my-team/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"status_origins": ["https://status.example.com", "http://localhost:3000"]}'
```

`PATCH` replaces the whole list; `[]` removes every origin. Each entry is exactly
what a browser sends in its `Origin` header: `http` or `https`, the host, a port
only if it is not the default one, in lowercase. Anything a browser never sends is
refused with a 400 naming the first bad entry, and nothing is saved:
`{"status_origins": ["https://status.example.com/: a path is not allowed, not even /"]}`.
No wildcard, no path (not even a trailing `/`), no query, fragment or user info,
no `:443` with https or `:80` with http, no duplicate. `GET /t/my-team/` shows the
list.

Then a script on `https://status.example.com` can do:

```js
const answer = await fetch("https://pulse.example.com/t/my-team/status");
const page = await answer.json();  // the same JSON as with curl
```

The answer to a listed origin carries `Access-Control-Allow-Origin` with that
origin and `Access-Control-Expose-Headers: ETag`, on a 200 and on a 304, so the
script can read the `ETag` and send it back in `If-None-Match` as the live page
does. Sending that header makes the browser ask first with `OPTIONS` (a
preflight); the answer is a 204 that allows `GET`, `HEAD` and `OPTIONS` and the
`If-None-Match` header, and the browser keeps it for 10 minutes. Any other origin,
`null` included, gets the same page without these headers, and its browser keeps
the answer from the script. Every answer of `/t/<slug>/status` carries
`Vary: Origin`. No cookies or
tokens are ever allowed (`Access-Control-Allow-Credentials` is never sent), and
no other endpoint sends CORS headers.

The list is read on every request that carries `Origin`: one query on the
organization's row, after the `SET search_path` every request's first query pays.
So an origin removed from it stops working on the next request. A request without
`Origin`, or with one that could never be listed such as `null`, still costs no
query while the page is cached. To see the headers:

```bash
curl -s -o /dev/null -D - -H 'Origin: http://localhost:3000' localhost:8100/t/my-team/status
```

`-D -` prints the answer's headers, `-o /dev/null` drops the body, and `-H` sends
the `Origin` a browser would. With the list above the headers include
`Access-Control-Allow-Origin: http://localhost:3000`; with another origin they do
not. Why a list per organization and no wildcard:
[ADR 0027](docs/adr/0027-cors-for-the-status-api.md).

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
their latencies counted in buckets. The hourly rows are kept for 91 days, one
more than the longest window the status page and the uptime endpoint read, so neither
table grows with time.

Beat queues the job at ten past every hour (`monitors.tasks.roll_up_checks`), and
a worker runs it. To see what it did, search the worker's log for its one line
per run:

```bash
docker compose logs worker | grep "rolled up"
```

It prints lines such as
`rolled up 72 monitor hours, deleted 0 checks and 0 old hours`.

Each organization is rolled up in one transaction that waits at most 1 s for a
lock (`ROLL_UP_LOCK_TIMEOUT_MS`). An organization whose table a migration holds is
skipped with `roll_up_checks skipped <slug>: waited 1000 ms for a lock; the next
run catches up` at `WARNING`, and the others are rolled up; the next run sums up
every hour it missed, and no check is deleted before its hour is summed up.

To run it now and not at ten past: `celery call` puts one message on the queue
and returns its id, and the worker picks it up within a second. The message can
be sent from any container that has the code, so `{api|worker|beat}` all work
(type one of them); the job itself always runs in `worker`.

```bash
docker compose exec worker celery -A config call monitors.tasks.roll_up_checks
```

What a reader of the API sees:

- Uptime and the check count are exact for every window.
- `p95_latency_ms` over 7 days is exact. Over 30 and 90 days it is read from the
  buckets and is within 5% of the real one. The hours store buckets and not
  their own p95 because percentiles of separate hours cannot be combined: the
  average of hourly p95 was tried first and said 460 ms where the rows said 193.
- A 30- or 90-day window starts at the top of an hour.

`PULSE_RAW_CHECK_DAYS` (default 7) is how long raw checks are kept; a window up
to that long is always computed from them. Options, measurements and what it
costs: [ADR 0024](docs/adr/0024-check-retention.md).

### Ended sessions

A session that was logged out, ended or expired is kept for 30 days, then deleted
with its refresh tokens; account events stay. Beat queues the job every day at
03:00 UTC (`accounts.tasks.delete_ended_sessions`), and a worker runs it, in
`public`. Its one line per run, in the worker's log:

```bash
docker compose logs worker | grep "ended sessions"
```

It prints lines such as `deleted 3 ended sessions`. To run it now: a Django
shell in `api` or `worker` (type one of them) queues the task from `public`, and
the worker runs it within a second. The shell first prints how many objects it
imported, which can be ignored.

```bash
docker compose exec {api|worker} python manage.py shell -c "from accounts.tasks import delete_ended_sessions; delete_ended_sessions.delay()"
```

Run twice, the second deletes nothing.

## Logs

Every process (`api`, `worker`, `beat`) writes one JSON object per line to stdout,
where Docker collects it ([ADR 0017](docs/adr/0017-json-logs-and-request-ids.md)).

```bash
docker compose logs -f api worker                              # as written
docker compose logs --no-log-prefix api | jq -R 'fromjson?'    # readable
docker compose logs --no-log-prefix worker | jq -R -c 'fromjson? | select(.level == "ERROR")'
```

`jq -R 'fromjson?'` skips the few lines that are not JSON, such as runserver's
start-up banner in development.

| Key                                         | On                                                        |
| ------------------------------------------- | --------------------------------------------------------- |
| `time`, `level`, `logger`, `message`        | every line                                                |
| `request_id`                                | every line written while a request is served, and by a task that request queued |
| `organization`                              | every line written for an organization: while a `/t/<slug>/` request is served, while a task runs in its schema, during its pass of the tick or the roll-up. The slug, as in the URL. Absent in public |
| `task_id`, `task`                           | every line written inside a Celery task                   |
| `method`, `path`, `status`, `duration_ms`   | `request finished`, one per request                       |
| `exc_info`                                  | a line that logs an exception: the traceback, as one string |

`PULSE_LOG_LEVEL` sets the level for all three.

### Following one request

Each request gets an id: the caller's `X-Request-ID` if it sent one of 1 to 64
characters from `[A-Za-z0-9._-]`, otherwise a new uuid4. It comes back in the
response's `X-Request-ID` header and is on every line the request causes,
including in the worker. Here the third failed "check now" opens an incident, and
the alert it queues is delivered by the worker under the same id:

```bash
curl -X POST localhost:8100/t/my-team/monitors/8/check/ -H "Authorization: Bearer $TOKEN" \
  -H 'X-Request-ID: demo-check-3'
docker compose logs --no-log-prefix api worker | jq -R -c 'fromjson? | select(.request_id == "demo-check-3")'
```

```json
{"level": "INFO", "logger": "core.middleware", "message": "request finished", "method": "POST", "path": "/t/my-team/monitors/8/check/", "status": 200, "duration_ms": 86, "request_id": "demo-check-3", "organization": "my-team", "time": "2026-11-13T08:02:47.486868+00:00"}
{"level": "INFO", "logger": "monitors.tasks", "message": "alert 3 sent: opened", "request_id": "demo-check-3", "organization": "my-team", "task_id": "7dbfae3c-c642-4c6e-a636-5b15427f683f", "task": "monitors.tasks.send_alert", "time": "2026-11-13T08:02:47.497594+00:00"}
```

A scheduled check was queued by beat, not by a request, so its lines have a
`task_id` and no `request_id`. One organization's lines, from the API and the
worker:

```bash
docker compose logs --no-log-prefix api worker | jq -R -c 'fromjson? | select(.organization == "my-team")'
```

### What is never logged

Query strings, request headers and request bodies: that is where tokens,
passwords and keys travel. The request line has the path only. Monitors are
logged by id, and httpx's own line per outgoing request, which has the full URL,
is turned off. `tests/core/test_request_id.py` logs in and makes a request with a
token and a query string, then checks none of the three is in any line.

## Health and readiness

|                    | `GET /health`                         | `GET /ready`                                        |
| ------------------ | ------------------------------------- | --------------------------------------------------- |
| Asks               | nothing                               | `SELECT 1` on Postgres, `PING` on Redis             |
| 200 means          | the process answers                   | and it can do its job                               |
| Otherwise          | no answer at all                      | 503, with the failed dependency named               |
| For                | whatever restarts a dead process      | whatever decides to send traffic, or to tell someone |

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

### Pulse watches itself

`api` is in `PULSE_ALLOWED_PRIVATE_HOSTS` and in `DJANGO_ALLOWED_HOSTS`
(`.env.example`), so a monitor can point at Pulse's own readiness:

```bash
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "pulse-ready", "url": "http://api:8000/ready", "interval_s": 30, "timeout_s": 10}'
```

`/ready` can need a `timeout_s` of 10, so `interval_s` must be above it. The times
below were measured with `interval_s` 10, which is now refused with a `timeout_s` of
10 (ADR 0008). With 30, the third failed check comes 60 to 90 s after the stop, so
keep the API stopped for two minutes.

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

The scheduler claims due monitors from Postgres, and a check, an incident and an
alert are all rows in Postgres. With it down there is nothing to queue and nowhere
to write. Pulse can report that its API is gone; it cannot report that its own
database is, because that is the one thing it needs in order to report anything.
`/ready` is the right signal, but something outside Pulse has to be the one
asking: a second instance elsewhere, or a heartbeat to an outside service that
alerts when the heartbeat stops.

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
08:03:59 monitor 8 ok=True error=None
08:03:59 Task monitors.tasks.run_check[229b3530-...] succeeded in 20.019698635005625s: None
```

The stop returned when the check was done, not after 80 s. With 5 s the check was
killed with nothing saved, and its lock outlived it: the next check of that
monitor logged `monitor 8 is already being checked, skipping`, and the monitor
went unchecked until the lock expired.

So the grace period has to be longer than the longest task. Celery kills a
`run_check` at 75 s (`CHECK_TIME_LIMIT_S`: twice the largest `timeout_s`, plus a
margin), which makes 80 s enough whatever a target does. `api` gets 35 s, because
gunicorn waits up to 30 s for requests in flight. `tests/test_project_files.py`
fails if either number drops below what it has to exceed.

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
- a `send_alert` that was running leaves its alert `pending`, and nobody is told.

`task_acks_late` would acknowledge after the task returns instead. A killed
worker's message then stays unacknowledged, and Redis hands it out again once the
visibility timeout has passed, one hour by default. For `run_check` that changes
nothing: its message expires after `interval_s` and is dropped. For `send_alert`
the alert would go out, an hour late.

Late acknowledgement means a task can run twice: once before the kill and once
after redelivery. That is safe only for a task that is idempotent, which is why
D6 made `send_alert` stop unless its row is still `pending`, and why the receiver
drops a repeat by its `alert_id`. Pulse keeps the default and relies on the grace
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
| `ok`   | 200                         | `ok: true`                                                                              |
| `500`  | 500                         | `wrong_status`                                                                          |
| `slow` | waits 10 s, then 200 (`"slow_seconds": 14` in the body changes the wait) | `timeout` (with `timeout_s` below the wait)              |
| down   | `docker compose stop flaky` | `dns`: a stopped container disappears from Docker's DNS, so the name no longer resolves |

`down` is deliberately not a mode: a crashed service doesn't answer politely, so
stopping the container is the realistic test. `docker compose start flaky` brings it back.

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
that matter and ignores the status code:

```bash
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @- <<'EOF'
{"name": "shop shallow", "url": "http://shop:8000/health", "timeout_s": 5, "interval_s": 30}
EOF
curl -X POST localhost:8100/t/my-team/monitors/ -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @- <<'EOF'
{"name": "shop deep", "url": "http://shop:8000/ht/", "timeout_s": 5, "interval_s": 30,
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

Only `api`, `worker` and `shop` join it. `shop-db` and `shop-redis` stay on shop's own
network: Pulse cannot reach them directly, exactly like a real dependency behind
someone else's service, and only learns about them through `shop`'s `/ht/`.

Monitor URLs are validated with a custom validator because Django's `URLValidator`
rejects hostnames without a dot (such as `shop` or `flaky`).

## Configuration

All settings come from environment variables in `.env` (never committed).
`.env.example` lists every variable with placeholder values.

| Variable               | Description                                                           |
| ---------------------- | --------------------------------------------------------------------- |
| `DJANGO_SECRET_KEY`    | Secret used by Django for signing. Required.                          |
| `DJANGO_DEBUG`         | `true` for local development, `false` otherwise. Defaults to `false`. |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hostnames Django will serve. Include `api` if Pulse monitors itself. |
| `WEB_CONCURRENCY`      | gunicorn worker processes in `api`. Defaults to `2`.                  |
| `PULSE_LOG_LEVEL`      | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, for every process. Defaults to `INFO`. |
| `PULSE_DEPENDENCY_TIMEOUT_S` | Seconds to wait for Postgres (any connection) or Redis (the `/ready` ping) before calling it unreachable. 1–10, default `2`. |
| `POSTGRES_DB`          | Database name.                                                        |
| `POSTGRES_USER`        | Database user.                                                        |
| `POSTGRES_PASSWORD`    | Database password.                                                    |
| `POSTGRES_HOST`        | Database host. `postgres` (the compose service name) inside Docker.   |
| `POSTGRES_PORT`        | Database port inside the Docker network. Defaults to `5432`.          |
| `PULSE_FAIL_THRESHOLD` | Failed checks in a row before an incident opens. 1–10, default `3`.   |
| `PULSE_OK_THRESHOLD`   | Successful checks in a row before it resolves. 1–10, default `2`.     |
| `PULSE_RAW_CHECK_DAYS` | Days a check is kept as its own row before only its hour's sums remain. 1–365, default `7`. |
| `PULSE_BACKUP_INTERVAL_HOURS` | Hours between dumps, counted from 02:00 UTC (_Backups_). 1–168, default `24`. Up to this much data can be lost. With a number that divides 24 the dumps are at the same hours every day. Read by `backup` only, which refuses to start, naming it, outside the range. |
| `PULSE_BACKUP_KEEP_DAYS` | Days a dump is kept. 1–365, default `7`. The newest is never removed. Read by `backup` only. |
| `PULSE_SIGNUP_LOCK_TIMEOUT_MS` | Milliseconds a signup waits for any lock (its turn to create its organization, they are created one at a time, or another signup with the same email) before answering 503. 100–30,000, default `2000`. |
| `CELERY_BROKER_URL`    | The queue. `redis://redis:6379/0` inside Docker. Required.            |
| `PULSE_WEBHOOK_URL`    | Where alerts are POSTed. Defaults to `http://catcher:8000/webhook`.   |
| `PULSE_WEBHOOK_SECRET` | Shared with the catcher; alerts are HMAC-signed with it. Required.    |
| `PULSE_ALERT_MAX_ATTEMPTS` | Delivery attempts per alert before it is marked failed. 1–10, default `5`. |
| `PULSE_WEBHOOK_TIMEOUT_S` | Seconds one delivery attempt may take. 1–30, default `5`. |
| `PULSE_REDIS_URL`      | Redis for the cache and the check locks. Defaults to `redis://redis:6379/1`, a different database from the broker's. |
| `PULSE_STATUS_CACHE_SECONDS` | Seconds a status page is served from the cache. 0–300, default `15`; `0` turns the cache off. |
| `PULSE_JWT_SECRET`     | Signs access tokens. Required, at least 32 characters, different from `DJANGO_SECRET_KEY`. Changing it makes every access token fail; refresh tokens keep working. After a leak, change it first, which stops tokens signed with the old one, then run `make end-sessions`, which ends every session: everyone logs in again ([ADR 0030](docs/adr/0030-sessions.md)). |
| `PULSE_JWT_TTL_SECONDS` | Seconds an access token is valid after `/login` or `/token/refresh`. 60–86400, default `900`. The session itself lasts 30 days, fixed. |
| `PULSE_ALLOWED_PRIVATE_HOSTS` | Comma-separated hostnames on private addresses that monitors may point at: your own targets, and `api` for Pulse itself (`flaky,shop,api`). Default: none. |
| `PULSE_RATE_LIMIT_PER_MINUTE` | Requests per minute from one client address, on the API. 1–6000, default `60`. |
| `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` | The same, on `/login`, `/reauth` and `/signup` together. 1–60, default `5`. |
| `PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE` | Wrong passwords a minute on `/login` for one email, from every address together, and on `/reauth` for one session. Over it, even the right password waits for the next minute. 1–60, default `10`. |
| `PULSE_NUM_PROXIES`    | Proxies in front of Pulse that add to `X-Forwarded-For`. 0–5, default `0`: the header is ignored. |

Parsing is done by the typed readers in `config/env.py` (`env_str`, `env_bool`,
`env_int`, `env_list`): a blank value counts as unset, a boolean accepts only
`true`/`false`/`1`/`0`, and a value that can't be parsed fails at startup with the
variable's name. `tests/config/` covers them with Hypothesis.

## Troubleshooting

- **`port is already allocated`**: another program (often another Compose stack) is using
  8100 or 5433. Stop it, or change the host port in `compose.yaml`.
- **The app container keeps restarting or exits**: check `docker compose logs api`.
  A `KeyError` means a variable is missing from `.env`.
- **`migrate` fails after pulling D8** (`InconsistentMigrationHistory`, or
  `column "owner_id" ... contains null values`): the user model changed and
  monitors now need an owner, so a database from before D8 cannot be migrated.
  Reset it with `docker compose down -v`, start the stack and run `migrate_all`.
- **A monitor's `interval_s` is higher after `make migrate`**: its `timeout_s` was not
  below it, so `monitors.0013` set it to `timeout_s + 1`. The old value is only in
  that command's output, one line per monitor: save it. A PATCH of both fields sets
  a lower one.
- **A monitor's `interval_s` is lower after `make migrate`**: it was above 86,400 s,
  so `monitors.0015` set it to 86,400 and its next check to within 24 hours. The
  old value is only in that command's output, one line per monitor with its schema
  first (`org_acme: monitor 7: interval_s 600000 -> 86400, above the maximum of
  86400`): save it. Nothing tells the monitor's assignee.
- **After pulling ticket 1 (organizations)**, a database from before cannot be
  migrated: its monitors are in `public`. Recreate it, which deletes its data:
  `docker compose down -v`, then `docker compose run --rm api python manage.py migrate_all`
  (Quick start, step 4). `make up` runs the second command too. A kept test
  database is from before too: run the tests once with `--create-db`.
- **CI fails at "API schema is current"**: with a warning that names a view, that
  view's method has no `extend_schema`; document it in its app's `openapi.py`. With
  a diff, `docs/openapi.yaml` is not what the code generates: run `make openapi`
  and commit the file. The same shows locally in
  `tests/core/test_openapi.py`.
- **`/docs` or `/redoc` is a blank page**: the browser did not get their files from
  `/static/`. With `DJANGO_DEBUG=true` (development) they are read from the
  installed packages: `docker compose exec api pip show drf-spectacular-sidecar`
  should print its version; if not, `make up` rebuilds the image with it. In the
  runtime image they come from `/static`, filled when the image is built:
  `docker build --tag pulse:runtime .`, then `docker run --rm pulse:runtime ls /static`
  should list `drf_spectacular_sidecar` (`--rm` removes the container afterwards).
- **`make migrate` fails with `a lock was not granted within 5000 ms`**: a backup
  is running (`make logs SERVICE=backup` shows when it is done), or a long
  transaction holds the table of the schema it names. The migration of that schema
  was rolled back, and the schemas after it were not started. Run `make migrate`
  again once the dump is written. `make up` runs the same command first and stops
  the same way during a dump (at 02:00 UTC, by default): run it again too.
- **`roll_up_checks skipped acme: waited 1000 ms for a lock`** in the worker's log:
  a migration held one of that organization's tables during the roll-up. Nothing
  is lost: the next hourly run sums up those hours too.
- **`backup not started: PULSE_BACKUP_INTERVAL_HOURS=... is out of range: 1 to 168`**
  in `make logs SERVICE=backup`, or the same for `PULSE_BACKUP_KEEP_DAYS` (1 to
  365), or `... is not a whole number`: the value in `.env` is outside the range in
  _Configuration_. Correct it, then `make up`.
- **`dump failed:` in `make logs SERVICE=backup`**: the reason follows (a wrong
  `POSTGRES_PASSWORD`, `No space left on device`). The earlier dumps are kept;
  `make backups` lists them, and `make backup` tries again at once.
- **Signup answers 503**: with `Retry-After: 5`, other signups were being created,
  or another with the same email had not finished, and this one waited longer than
  `PULSE_SIGNUP_LOCK_TIMEOUT_MS`; try again. With
  `Retry-After: 30`, the template schema is missing, or behind or ahead of the
  code that is running (the log says which, under `organization not created`):
  `make migrate` with the deployed code, or finish the deploy.
- **A monitor on `http://api:8000/ready` reports `wrong_status` with 400**: `api`
  is missing from `DJANGO_ALLOWED_HOSTS`. `blocked` means it is missing from
  `PULSE_ALLOWED_PRIVATE_HOSTS`.
- **`denied` when pulling `ghcr.io/wbaghdadi20/pulse`**: the package is still
  private. See _Releases_.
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
- **403 `reauth_required`**: the action needs a password typed in the last 5
  minutes, and the token came from a refresh, or from a login or a `/reauth`
  longer ago.
  `POST /reauth` with the password, then send it again with the new token.
- **403 `role_not_allowed`**: your role in this organization does not allow the
  action (Roles, under _API_). `GET /t/<slug>/` shows your `role`; confirming the
  password does not change it. Only the owner can make you an admin.
- **404 for a monitor id a colleague gave you**: as a member you reach only
  the monitors assigned to you; any other, unassigned ones included, answers the
  404 of an id that does not exist.
- **`password authentication failed for user`**: Postgres only applies `POSTGRES_PASSWORD`
  when its data volume is first created. If you changed the password in `.env` later,
  reset the database with `docker compose down -v` (deletes all data), then
  `docker compose up -d --wait` and run `migrate_all` again.

## Releases

A release is a version tag on `main`. Pushing the tag runs
`.github/workflows/release.yml`: the CI checks again, on the tagged commit, then
the image is built and pushed to GitHub's registry as
`ghcr.io/wbaghdadi20/pulse:<tag>` and `:latest`
([ADR 0020](docs/adr/0020-ci-and-releases.md)).

### Cutting one

```bash
git switch main && git pull
git tag -a v0.2.0 -m "v0.2.0"
git push origin v0.2.0
```

Tag `main`, after the pull request is merged. "Rebase and merge" gives the
commits new hashes, so a tag made on the branch names commits that never reach
`main`. Never move or reuse a tag: a published version would change under whoever
runs it. A bad release is followed by the next patch version.

### Which number

Versions are `MAJOR.MINOR.PATCH`
([semantic versioning](https://semver.org/)). Ask what someone running the
previous version has to do:

| They have to                                                            | Bump  | Examples                                                           |
| ----------------------------------------------------------------------- | ----- | ------------------------------------------------------------------ |
| nothing                                                                 | PATCH | a bug fix, a faster query, a dependency update                     |
| nothing, but there is something new to use                              | MINOR | a new endpoint, an optional field, a setting with a default        |
| change a client, their `.env`, their alert receiver, or reset their data | MAJOR | a removed or renamed field, a new required variable, a changed alert payload, a migration that cannot run on existing data |

While the version starts with `0.` nothing is promised stable yet, and a breaking
change bumps MINOR. A tag such as `v0.2.0-rc.1` is a pre-release: it is published
under its own name and `latest` does not move.

### Running one

`compose.release.yaml` replaces the `build:` of `api`, `worker` and `beat` with the
published image. `catcher` and `flaky` are test tools, not part of a release, and
are still built locally, as `backup` is, from `backup/` in the same checkout.

```bash
export PULSE_VERSION=v0.1.0
docker compose -f compose.yaml -f compose.release.yaml pull api worker beat
docker compose -f compose.yaml -f compose.release.yaml up -d --wait
docker compose -f compose.yaml -f compose.release.yaml exec api python manage.py migrate_all
docker compose -f compose.yaml -f compose.release.yaml images api   # which version is running
```

To roll back, set `PULSE_VERSION` to the previous tag and run `up -d` again. That
changes the code, not the database: migrations the newer version applied stay
applied. A version with organizations cannot go back to one without them: their
monitors are in `public`. Restore a dump from before
([docs/RESTORE.md](docs/RESTORE.md)), or recreate the database (_Troubleshooting_).

Only between versions without organizations: going back to one without
`monitors.0013` (the rule that `timeout_s` is below `interval_s`) needs one step
first, while the newer version still runs. On a database with organizations this
command would also undo `monitors.0014` and drop every assignee: never run it there.

```bash
docker compose -f compose.yaml -f compose.release.yaml exec api python manage.py migrate monitors 0012
```

It drops the constraint; the raised intervals stay. Without it the older code
answers 500 to such a pair, and that error's log line carries Postgres's "Failing
row contains" detail: the monitor's name, URL and assertions, which the logs
otherwise never hold (SECURITY.md).

Between versions with organizations: going back to one without `monitors.0015`
(`interval_s` at most 86,400) needs two steps first, while the newer version still runs, in this order. The first
unapplies it in the template new organizations are cloned from; from then on until
the older version runs, signups answer 503, as the template is behind the code. The
second unapplies it in every organization (and in `public`, where it only changes
the record); it does not reach the template.

```bash
docker compose -f compose.yaml -f compose.release.yaml exec api python manage.py migrate_schemas monitors 0014 --schema=tenant_template
docker compose -f compose.yaml -f compose.release.yaml exec api python manage.py migrate_schemas monitors 0014
```

They drop `ck_monitor_interval_at_most_day`; the lowered intervals stay. In the other
order, an organization signed up between the two keeps the constraint. Without the
second, the older code answers 500 to an `interval_s` above 86,400, with the same
"Failing row contains" log line. Without the first, every signup answers 503 on the
older version: the template would hold a migration it does not have.

A new package on ghcr.io is private, even when the repository is public. Until
its visibility is changed (the package's page on GitHub, _Package settings_,
_Change visibility_), pulling needs `docker login ghcr.io` with a token that has
the `read:packages` scope.

## Development

Install the git hooks once after cloning (requires [pre-commit](https://pre-commit.com/)):

    pre-commit install

Run all checks manually with `pre-commit run --all-files`.
The hooks run ruff and mypy (strict, with django-stubs). Run the type checker alone with `mypy`.

`compose.override.yaml` is merged automatically by Docker Compose. It builds the
image's `dev` stage, mounts the code into the `api` container and runs Django's
`runserver`, which reloads on save. To run the image that is published instead,
with gunicorn:

    docker compose -f compose.yaml up --build -d --wait

Passing -f compose.yaml tells Compose to use only that file, so the override isn't merged in.

### The image

One `Dockerfile`, two images
([ADR 0019](docs/adr/0019-image-stages-and-requirements.md)):

| Target    | Contains                                                         | Built by                                  |
| --------- | ---------------------------------------------------------------- | ----------------------------------------- |
| `runtime` | the packages in `requirements.txt` and the four app packages     | `compose.yaml`, CI, the release           |
| `dev`     | the same, plus `requirements-dev.txt` and the whole repository   | `compose.override.yaml`                   |

A `builder` stage installs the runtime packages into `/venv`; `runtime` copies
that one directory and the code onto a clean `python:3.14-slim`, then
`collectstatic` copies the files the docs pages load into `/static`, which
WhiteNoise serves at `/static/` (outside `/app`, which the development containers
mount over). Both run as the user `app`, not root (`docker compose exec api whoami`), and `api`, `worker` and
`beat` are the same image started with different commands.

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
them, and `dev` 635 MB. The 38 MB are drf-spectacular and its dependencies, and
Swagger UI's and ReDoc's files twice: once installed, and once (11 MB) collected
into `/static`. Compressed, `runtime` went from 73.6 MB to 81.7 MB, measured with:

```bash
docker build --tag pulse:runtime .
docker save pulse:runtime | gzip -1 | wc -c
```

The first builds the `runtime` stage (the last one, so no `--target`) and names it
`pulse:runtime`. `docker save` writes that image as one archive to its output,
`gzip -1` compresses it quickly (as a registry roughly does), and `wc -c` counts
the bytes.

A new dependency goes into one of two files, each pinned:

```bash
pip install <package>
pip freeze            # copy the new lines into the file they belong to
```

`requirements.txt` if the app imports it, `requirements-dev.txt` (which starts
with `-r requirements.txt`) if only tests or tools do. The tests cannot notice a
package on the wrong side, because they run with both installed; CI's last step
runs the built image for that reason.

### Continuous integration

`.github/workflows/ci.yml` runs on every pull request and every push to `main`
([ADR 0020](docs/adr/0020-ci-and-releases.md)). One job, in this order, stopping
at the first failure:

| Step                         | Runs                                                                 |
| ---------------------------- | -------------------------------------------------------------------- |
| Lint (ruff)                  | `ruff check .` and `ruff format --check .`                           |
| Types (mypy)                 | `mypy`                                                               |
| Migrations match the models  | `manage.py makemigrations --check --dry-run`                         |
| API schema is current        | `manage.py spectacular --validate --fail-on-warn` into a temporary file, then `diff -u` with `docs/openapi.yaml`. Fails on a warning, an invalid schema or any difference: run `make openapi` and commit the file |
| Tests (pytest)               | `pytest -n auto --cov`, with `HYPOTHESIS_PROFILE=ci`                 |
| Image builds (docker build)  | `docker build .`                                                     |
| Image works                  | `migrate_all`, start the API and a worker from that image, `/ready`, sign up with an organization, log in, list its monitors, fetch `/schema`, `/docs` and a Swagger UI file under `/static/`, ping the worker |

Postgres and Redis run as service containers. The steps run on the runner itself,
where those are on `localhost` and not under their Compose names; the workflow sets
`POSTGRES_HOST`, `CELERY_BROKER_URL` and `PULSE_REDIS_URL` accordingly. A second
job runs the catcher's tests, and a third the backup service's, in its own image
against a Postgres service container. The check `ci` is required on `main`: a red pull
request cannot be merged.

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
(`tests/monitors/`, `tests/core/`, `tests/accounts/`, `tests/orgs/`), with the
shared fixtures in `tests/conftest.py` so every app can use them: `api` (a client
logged in as `user`, with the token of a session opened directly instead of through
`/login`; `token_for(user)` gives one),
`anon` (no token), `monitor`, `fake_check`, and `dns`, which replaces the resolver
for every test so none looks a name up for real.

Every test database holds the template schema and two organizations, `acme` and
`globex`, created once. A test that uses the database runs inside `acme`'s schema,
`user` is its owner, and the clients send any path the public URLs do not know to
`/t/acme/...`. `with globex:` runs a block in the other one. `membership_of(person)`
adds someone as the owner while the organization has none, as a member after;
`membership_of(person, role=...)` says which. `assignee_problems()` and
`owner_problems()` check every organization: each monitor's assignee is one of its
active members, and each organization has exactly one owner with an account (acme
and globex are skipped while no test has given them a member). A test of the tick,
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
It is about 9 s with `-n auto` against 22 to 29 s serially (16 cores).

The kinds of tests, fastest first:

| Where                                                                | What                                                                        | Needs             |
| -------------------------------------------------------------------- | --------------------------------------------------------------------------- | ----------------- |
| `tests/monitors/test_incidents.py`, `test_validators.py`             | pure logic                                                                  | nothing           |
| `tests/monitors/test_incidents_properties.py`                        | Hypothesis: random up/down sequences through `decide()`, four invariants    | nothing           |
| `tests/monitors/test_checks.py`                                      | `probe()` against `httpx.MockTransport`: every `error_type`, no network     | nothing           |
| `tests/monitors/test_clients.py`                                     | the two shared httpx clients against a loopback server that counts connections | nothing        |
| `tests/monitors/test_api.py`, `test_incident_flow.py`, `test_status_page.py`, `tests/core/` | the full stack through DRF's `APIClient`             | the test database |
| `tests/monitors/test_claim.py`                                       | claiming due monitors, including a second connection that must not wait      | the test database |
| `tests/monitors/test_locks.py`, `test_tasks.py`                      | the check lock against a real Redis (database 15, emptied around each test)  | Redis             |

Two things are injectable so tests can control them: `probe(monitor, client=...)`
takes an httpx client (tests pass a fake transport; production passes nothing and
gets the process's shared client from `monitors/clients.py`), and
`get_uptime(..., now=...)` takes the current time. The database tests are the ones marked `django_db`, so
`-m "not django_db"` is the unit/integration switch: no extra markers to maintain.
Coverage is configured in `pyproject.toml`; the suite sits at ~97%.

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
mutants, 0 survivors**, so the scope is the whole `monitors/` and `core/` source
(migrations, models, admin and apps excluded). Scores on D5:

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
remain in `alerting.deliver` are equivalent mutants (`sort_keys`, the JSON separators,
`refresh_from_db` field list): they change bytes that are signed and verified
consistently either way, so no behaviour a test could observe. `send_alert` itself has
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
