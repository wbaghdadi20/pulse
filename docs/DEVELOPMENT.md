# Development

Working on Pulse's code: the development stack and its commands, the targets it
watches, how the image is built, what CI runs, and the tests. Getting it running
the first time: [README, _Try it_](../README.md#try-it). The rules for a change
and a pull request: [AGENTS.md](../AGENTS.md).

Install the git hooks once after cloning (requires [pre-commit](https://pre-commit.com/)):

    pre-commit install

Run all checks manually with `pre-commit run --all-files`.
The hooks fix a missing final newline and trailing whitespace, check YAML files,
large files and private keys (pre-commit-hooks), validate the Dependabot file and
the workflows against their schemas (check-jsonschema), and run gitleaks on what is
staged, ruff and mypy (strict, with django-stubs). When a document changes,
`.github/check-links` checks the links between all of them; it needs Docker running. Run the type checker alone with `mypy`. pre-commit downloads Go to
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

## Everyday commands

Typed in the repository's root folder. `{a|b|c}` means "one of these": type one
name, without the braces. `<...>` is something you fill in.

| Command                                              | What it does                                     |
| ---------------------------------------------------- | ------------------------------------------------ |
| `docker compose up --build -d --wait --wait-timeout 180` | Build and start everything in the background, and return once every service is healthy; fail if one is not within 180 s |
| `docker compose ps`                                  | Show running services and their health           |
| `docker compose logs -f {api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Follow one service's logs (Ctrl+C stops following). `api`: requests. `worker`: checks that are not `up`, and mail that is not an alert. `deliveries`: each attempt to a destination. `scheduler`: each tick |
| `docker compose exec {api\|worker\|deliveries\|scheduler\|beat} python manage.py <command>` | Run a Django management command inside a running container. The five run the same code, so any of them works |
| `docker compose restart {api\|worker\|deliveries\|scheduler\|beat\|postgres\|redis\|catcher\|flaky\|mailpit\|backup}` | Stop and start one service              |
| `docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'` | Open `psql` on Pulse's database (`\q` leaves) |
| `docker compose -f shop/compose.yaml {stop\|start} {shop\|shop-db\|shop-redis}` | Stop or start one part of the `shop` target, a separate Compose project |
| `docker compose down`                                | Stop everything (database data is kept)          |
| `docker compose down -v`                             | Stop everything **and delete the database data** |

`exec` runs a command in a container that is already running. `run --rm` starts a
new one for the command and removes it afterwards, which is what the Quick start
uses for `migrate_all` before anything is up.

## Shortcuts

The `Makefile` wraps the commands typed most. It is optional: each target prints
the commands it runs, and they are the ones in the table above and in
[LOADTEST.md](../LOADTEST.md); `status`, `demo-ready` and `demo-alerts` print only
their result. `make` alone lists the targets. A value is given as
`NAME=value` after the target.

| Shortcut | What it does |
| --- | --- |
| `make help` | Lists every target with its one-line help, as `make` alone does |
| `make migrate-orgs-back TO=<migration>` | With every process stopped (`make down` first), `manage.py migrate orgs <TO>` in a one-off `api` container: undoes **every** migration of `orgs` after `TO`, in development only, while writing a new one. Going back before `orgs.0007` also drops roles, invites, schema releases, the operator log, and deletion and purge records, so it is never a way back for a release, which restores a backup instead ([docs/RESTORE.md](RESTORE.md)): with `PULSE_VERSION` set it refuses and runs nothing. Undo: `make up` |
| `make seed` | `manage.py seed_demo`: the organizations `acme` and `globex`, an owner in each (`owner@acme.test`, `owner@globex.test`), and in `acme` one account per kind of role, to try each by hand: `admin@acme.test` (admin), `lead@acme.test` (lead of team `ERP`), `dev@acme.test` (member of `ERP`) and `member@acme.test` (in no team); it prints every password. In `acme` too: the `shop` and `shop deep` monitors, public and in no team, and `flaky` (`http://flaky:8000/`), private, in `ERP`, with `dev@acme.test` as its contact. In each organization, three destinations: the webhook `general` into the catcher's inbox `<slug>-general`, the Slack channel `chat` into `slack-<slug>chat`, and, while mail is on, the mailbox `on-call` (`oncall@<slug>.test`, in Mailpit). Running it again adds nothing. Development only: the passwords are in the code, so it refuses to run unless `DJANGO_DEBUG` is `true` |
| `make test` | All tests, in parallel. One file: `make test ARGS=tests/monitors/test_retention.py` |
| `make openapi` | Writes `docs/openapi.yaml` from the code, after changing an endpoint (_Changing the API_). Fails, naming the view, on any schema warning |
| `make release-check TAG=v0.2.0` | Before tagging: whether the tag is `v` + `info.version` of `docs/openapi.yaml`, the release workflow's check ([README, _Releases_](../README.md#releases)) |
| `make psql` | Opens `psql` on Pulse's database. Another one: `make psql DB=pulse_loadtest` |
| `make explain ORG=<slug> MONITOR=<id> DAYS={7\|30\|90}` | `EXPLAIN (ANALYZE, BUFFERS)` of the uptime query over raw checks (`monitors/uptime.py`) in that organization's schema, read from `organizations` by slug (`ORG` defaults to `acme`; an unknown one ends with `relation "checks" does not exist`): how Postgres runs it, how long it took and how many pages it read. Over 7 days it is the whole uptime query; over 30 and 90, once the hourly roll-up has reached into the window, the API reads the hourly sums and runs this query only on the checks since ([OPERATIONS.md, _Data retention_](OPERATIONS.md#data-retention)). On the data `seed_checks` adds to `acme`: `make explain ORG=acme MONITOR=<a seed-N id> DAYS=30`. On the load test's: `make explain DB=pulse_loadtest ORG=loadtest MONITOR=<id> DAYS=30` |
| `make status` | Prints the state (`up`, `degraded`, `maintenance`, `down` or `unknown`) and the name of each monitor on `acme`'s status page. Another organization: `make status ORG=my-team` |
| `make rollup` | Queues the hourly roll-up of checks now ([OPERATIONS.md, _Data retention_](OPERATIONS.md#data-retention)) |
| `make demo-ready` | Checks what an outage demo needs: Pulse, not in load-test mode, `worker`, `deliveries`, `scheduler` and `beat`, the three `shop` containers, the catcher, Mailpit, every monitor on `acme`'s status page up (`make seed` puts them there). Each line is `ok`, or `FAIL` with the command that fixes it |
| `make demo-break` | Stops `shop-redis`. The deep monitor on `shop` fails while the shallow one stays up (_shop_). **Undo: `make demo-fix`** |
| `make demo-fix` | Starts `shop-redis` again |
| `make demo-watch` | Follows the logs of `worker` and `deliveries`, showing only failed checks and deliveries sent or failed. Ctrl+C stops it |
| `make demo-alerts` | Lists what the catcher's inboxes received, newest first: for a webhook the time, inbox, event, monitor, `incident_state` and the start of the signature, with `destination=<id>` in place of the monitor and state for a destination's test (`ping`); for a Slack message the time, inbox and its line |
| `make loadtest-up`, `make loadtest-seed`, `make loadtest`, `make loadtest-down` | The load test, in that order: [LOADTEST.md](../LOADTEST.md), _Running it_. The seed puts everything in one organization, `loadtest`, and the users call `/t/loadtest/...`. **`make loadtest-up` stops the checks until `make loadtest-down`** |
| `make loadtest-compare BASE=main HEAD=HEAD` | The same load against two commits, five runs each, alternating, in Compose projects of their own: [LOADTEST.md](../LOADTEST.md), _Comparing two commits_. The results go to `loadtest/results/`. **If it stopped halfway: `make loadtest-compare-continue RESULTS=<its file>`, or undo with `make loadtest-compare-down`** |
| `make loadtest-compare-prepare`, `make loadtest-compare-run RESULTS=<file>`, `make loadtest-compare-report RESULTS=<file>` | The parts of `loadtest-compare`, one at a time: build both commits and seed a database for each without measuring; only the next run; every run and each side's mean, min and max ([LOADTEST.md](../LOADTEST.md), _Comparing two commits_) |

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
| `slow` | waits 10 s, then 200 (`"slow_seconds": 14` in the body changes the wait) | `timeout` with `timeout_s` below the wait; `degraded` with the wait below `timeout_s` and above the monitor's threshold ([README, _Slow responses_](../README.md#slow-responses)) |
| down   | `docker compose stop flaky` | `dns`: a stopped container disappears from Docker's DNS, so the name no longer resolves |

`down` is deliberately not a mode: a crashed service doesn't answer politely, so
stopping the container is the realistic test. `docker compose start flaky` brings it back.

An answer that comes back after `timeout_s` is a `timeout` too, even when it is
whole: an empty body, or the answer to a `HEAD`, is never stopped by the deadline
between chunks of the body, so before outcomes such an answer passed
([ADR 0010](adr/0010-check-deadline.md), amended 2026-12-02).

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
invalid, and always `down` ([ADR 0037](adr/0037-check-outcomes-and-expected-status.md)):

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

## catcher: the alert inbox

`catcher/` is a tiny FastAPI app standing in for a customer's receiver. It keeps
one inbox per webhook destination: `PUT /inboxes/<name>` with
`{"secrets": ["<the destination's whsec_ secret>"]}` registers one, and the
destination's URL is `http://catcher:8000/hooks/<name>`. A delivery signed with
another secret is answered 401 `bad signature`, one whose signed time is more than
`CATCHER_REPLAY_WINDOW_S` (300, in `.env`) seconds from the catcher's clock 401
`stale timestamp`, one to an unknown inbox 404, and one whose `webhook-id` is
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

## Watch it work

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

The second outage starts soon after the first one ended, so it is a `repeat`: it takes
ten passing checks to end, about 5 minutes at `flaky`'s interval, not two
([README, _Incidents and flap protection_](../README.md#incidents-and-flap-protection)).

Useful when something doesn't move:

```bash
docker compose exec worker celery -A config inspect ping        # is a worker listening on the queue?
docker compose exec worker celery -A config inspect registered  # which tasks it knows (unregistered task = module not imported)
docker compose exec redis redis-cli llen celery                 # messages waiting in the default queue
```

## Branches

`main` always works and can be released at any commit. Every other branch is
short-lived. How a branch is named and a pull request merged:
[AGENTS.md, _Git and pull requests_](../AGENTS.md#git-and-pull-requests).

| Branch | For | Ends |
| --- | --- | --- |
| `feat/`, `fix/`, `docs/` and the other names of AGENTS.md | one change, cut from `main` | merged when reviewed and green, then deleted |
| `experiment/<name>` | comparing options or measuring one | never merged. The result goes into the ADR, design or pull request it decides, with the base commit, the workload and the commands, enough to repeat it. The winner is written again as a clean pull request, and the branch is deleted. It holds no real data or secrets: the repository is public, and deleting a branch does not take back what was pushed |
| `release/X.Y` | a fix for a released version when `main` cannot be released instead (below) | none exists, and Pulse cannot release from one yet |

There is no permanent `develop`, `testing` or release branch.

- **At most three feature pull requests are being merged at a time**: rebased,
  reviewed again and tried. The others wait, and are rebased when their turn
  comes. It limits what is being merged, not what is open. Three is a working
  rule, not a measurement of Pulse.
- **A feature people can see is tried by the product's owner before the merge**,
  from its branch.
- **A change is merged finished.** Rarely, one is merged in parts: what is
  unfinished stays switched off by a setting whose default is off, and the pull
  request that finishes it, or the next one, removes the setting.

### Fixing a released version

A fix is released from `main` ([README, _Cutting one_](../README.md#cutting-one)),
together with whatever was merged before it. A security fix too: it is merged and
released from `main` at once.

A branch `release/X.Y`, cut from that version's last tag, is only for a fix that
hosts need while they cannot take `main`, for example because it holds a breaking
change. The fix goes into `main` first, so that the next release cannot lose it, and
is then copied to the branch (`git cherry-pick -x`, which names the original commit).

**Pulse cannot release from a branch yet, and nobody tags one**, a branch for 0.2
included. From v0.3.0 on, `release.yml` refuses such a tag; v0.2.0's does not, and
would move `latest` back to the older version. Until the list below is built and
tried with a pre-release, a host that cannot take `main` gets no fix, security
fixes included:

- **Version pull request**: _Cutting one_, step 1, on the branch: the version,
  `PREVIOUS_RELEASE`, `docs/openapi.yaml` and the upgrade notes, whose file name
  `main` uses for its own next release.
- **`release.yml`**: a tag runs the workflow of its own commit, so the change must be
  on the branch too. It accepts `main` or the matching `release/X.Y`, nothing else.
- **Ruleset**: pull requests and green checks are required on `main` only.
- **`compat`**: on `main` it compares with the newest tag `main` contains, so it does
  not see a release made on the branch. A fix with a migration stays on `main` only
  ([ADR 0020](adr/0020-ci-and-releases.md)).
- **Weekly image scan**: it also takes the newest tag `main` contains, so the
  branch's release would run unscanned.
- **Weekly audit** (`pip-audit` and the image scan in `ci.yml`): scheduled runs cover
  `main` only.
- **Dependabot**: it proposes updates for `main` only.
- **`latest`**: `promote` leaves it on the newer release, but the release page would
  still list it for the fix. Which release GitHub then labels "Latest" is to be checked.

### Why this way

| Option | Gives | Costs |
| --- | --- | --- |
| **Short branches from `main`, a release branch only on need (chosen)** | one line of history to test, review and release; conflicts stay small while branches are short | `main` has to stay releasable, so every change is finished and reviewed before it merges |
| A permanent `develop` or `testing` branch beside `main` (git-flow) | a place where features meet before a release | every change is merged and tested twice, and the two branches drift. Its author [now advises](https://nvie.com/posts/a-successful-git-branching-model/) a simpler flow for software delivered continuously, and says git-flow may still fit software that is explicitly versioned or supported in several versions. Pulse is explicitly versioned, but only its newest version gets fixes, so a second permanent branch would have nothing to hold |
| A branch for every release, kept for fixes, as [Django does](https://docs.djangoproject.com/en/dev/internals/release-process/) | fixes for people who stay on an older version | each fix is copied, tested and released once per supported version. Pulse releases from `main` only, so today only the newest version gets fixes |

[DORA's research](https://dora.dev/capabilities/trunk-based-development/) finds
better delivery in teams with three or fewer active branches, merged at least
daily and without code freezes. Pulse has seen the opposite: on 2026-12-29, after
the freeze for v0.3.0, 30 open pull requests were at least 109 commits behind
`main`, and 27 of them conflicted (`git merge-tree` of each head with `d386206d`).
Fixing on `main` first and copying to the release branch is
[trunk-based development's rule](https://trunkbaseddevelopment.com/branch-for-release/).

**When to revisit:** customers stay on an older version and need fixes for it,
probably after 1.0.0. Then the list above is built, and how long a version gets
fixes is decided and published first.

## Changing the API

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

## The image

The root `Dockerfile` has two build targets of the `pulse` image
([ADR 0019](adr/0019-image-stages-and-requirements.md)); only `runtime` is
published. The release's other image, `pulse-backup`, is built from
`backup/Dockerfile` and holds no Pulse code ([README, _What a release
is_](../README.md#what-a-release-is)):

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
and `postgres:16`, compose's `postgres:16`, `redis:7` and `mailpit` the same
way), so CI and the release start from the
same bytes. The digest is the multi-platform one, so an arm64 machine builds too.
Dependabot opens a PR when it moves; to move it by hand, print the new one, on the
host:

```bash
docker buildx imagetools inspect python:3.14-slim
```

and copy the `Digest:` line's `sha256:...` (the index, the first one printed, not
a platform's) into every `FROM` that names the image, then build and test as for
any PR ([ADR 0043](adr/0043-supply-chain-checks.md)).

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

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and every push to `main`,
every Monday at 05:23 UTC on `main`, and on demand (_Actions_ tab, _CI_, _Run
workflow_): new advisories arrive against pins that did not change
([ADR 0020](adr/0020-ci-and-releases.md),
[ADR 0043](adr/0043-supply-chain-checks.md)). GitHub e-mails a scheduled
run's failure to whoever last changed its `cron` line.
Five jobs run side by side: `ci`, `compose`, `compat`, `catcher` and `backup`. The
weekly scan of what production runs is a workflow of its own, `image-scan.yml`
(_The weekly image scan_, below).
The job `ci`, in this order, stopping at the first failure:

| Step                         | Runs                                                                 |
| ---------------------------- | -------------------------------------------------------------------- |
| Secrets (gitleaks)           | downloads gitleaks 8.30.1, checks its sha256 against the value in the workflow, then `gitleaks git --config .gitleaks.toml --redact --exit-code 1 --log-opts=HEAD .` on every commit (the checkout has `fetch-depth: 0`). `.gitleaks.toml` adds a rule for Pulse API keys to gitleaks' own and allows only the example key of the API docs, the production template's empty `PULSE_JWT_SECRET=` and the placeholder `PULSE_SECRETS_KEY` values of the templates and tests. |
| Secrets key                  | a `PULSE_SECRETS_KEY` made for this run: a key published in the repository fails the start checks with `DJANGO_DEBUG` off (`pulse.E033`) |
| Known vulnerabilities in the packages (pip-audit) | `pip-audit --strict --no-deps --disable-pip --progress-spinner off -r requirements.txt -r requirements-dev.txt`: fails on any known vulnerability in a pinned package. Both files by name: with `--disable-pip` the `-r` inside `requirements-dev.txt` is not followed |
| Lint (ruff)                  | `ruff check .` and `ruff format --check .`                           |
| Tenant boundaries (script)   | `python .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py`: fails on a foreign key across schemas, or a schema switch outside `orgs/tenancy.py` and `orgs/middleware.py` (tests and migrations included) without `# noqa: TID251` on one of its lines; prints SQL built in Python for review |
| Migration rules (script)     | `python .claude/skills/pulse-data/scripts/check-migrations.py --all`: every migration of the root apps; the two released before their rule print as `known` |
| Links between the documents (lychee) | `.github/check-links`: fails on a link to a missing file or heading in any Markdown file, without a network ([ADR 0064](adr/0064-documentation-by-audience.md)) |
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
mode and an SFTP server started in the job (the off-site copy's tests), a process
per core (pytest-xdist is mounted beside the image, not installed in it), then scans
that image as above. When the audit or a scan fails: DEBUGGING.md, _When a
supply-chain check fails_.

The job `compose` runs the production stack as a host does
([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md),
[ADR 0053](adr/0053-deployment-artefact.md)): every Compose command through
`deploy/release compose`, on images named by digest, with an `.env` made from
`.env.production.example` and secrets generated for the run, never printed. On a pull request the two images
are built in the job and pushed to a registry of its own (`registry:2` on
`localhost:5000`), so a missing image fails instead of coming from Docker Hub; their
digests are read from that registry, the local copies removed, and the digests
written to `.release-images` under `PULSE_VERSION=v0.0.0-ci`, a tag the registry
does not have. Compose then pulls each by digest, as a host does a release's
images, and as this job does a release's candidates, recorded from their
references.

| Step | Checks |
| --- | --- |
| A production .env from the template | the `.env` above, from `.env.production.example` |
| Images by digest, recorded as a host records them | `docker build` of `.` and `backup/`, pushed and recorded as above, or, in a release, the candidates' digests recorded |
| Only through deploy/release | a bare `docker compose -f compose.yaml -f compose.release.yaml` refuses: `required variable PULSE_IMAGE is missing a value`, or `PULSE_BACKUP_IMAGE`'s, whichever image Compose reads first |
| Only Pulse's services | the template starts `api backup beat deliveries postgres redis scheduler worker`, no `catcher` or `flaky` |
| Migrates | `run --rm api python manage.py migrate_all`, as `make up` does first |
| Starts healthy | `up -d --wait --wait-timeout 300`: nothing is built by Compose, as on a host |
| Deploy checks | `manage.py check --deploy --fail-level WARNING` in `api` |
| HTTPS behind a proxy | with `Host` and `X-Forwarded-Proto` sent by hand: plain HTTP answers `301` to `https://`, HTTPS answers carry `Strict-Transport-Security: max-age=31536000`, `/health` and `/ready` answer 200 over HTTP |
| A forged client address is not believed | six logins from six addresses the client put into `X-Forwarded-For`, with the one a proxy adds after them, get five 401s and a 429: the limit counts the proxy's address |
| Memory limits and the worker's concurrency | every service but `postgres` has a memory limit, `worker` runs `--concurrency 4`, and each service is on its networks only (`api` on `default` and `edge`) |
| The database's log holds no secret | `.github/database_log_smoke.py`: a signup with a taken email and a monitor with a taken name, both 409 through the API, are in Postgres's log by constraint name, without the password hash, the monitor's URL or the email |
| The tick runs in the scheduler | the `queued N checks` line of a tick is in `scheduler`'s log, never in `worker`'s |
| A stopped process comes back | `kill -TERM 1` in `worker`, `deliveries`, `scheduler`, `beat`, then `api`: each is started again and healthy |
| Redis keeps its data | a key survives `kill redis`, then `down` and `up` |
| Container logs | always, even after a failure: every service's log |

The job `compat`, which compares the commit with the last release, is described in
[README, _Continuous integration_](../README.md#continuous-integration).

### The weekly image scan

`.github/workflows/image-scan.yml` scans what production runs every Monday at
05:23 UTC, and on demand (_Actions_ tab, _Image scan_, _Run workflow_), never on a
pull request, a push or a release, so it blocks nothing
([ADR 0053](adr/0053-deployment-artefact.md), D8 as amended 2026-12-18). A red run
means this scan, nothing else.

| Job | Does |
| --- | --- |
| `list` | the newest release that is not withdrawn (`.github/released_tag.py`), its `pulse` and `pulse-backup`, and every image of that release's own `compose.yaml`, read from its tag, that is not built and not in the `demo` profile (postgres and redis; a new one is picked up with the release that adds it) |
| `scan` | one job per image: pulls it, runs Grype as `ci` does (`.grype.yaml`, fixed only, High and above), then `python .github/image_scan.py classify` reads both outcomes and Grype's JSON report and says, in the job's summary, `clean`, fixable vulnerabilities (listed in the log), could not be pulled, or not scanned to the end. The job is red for anything but `clean`: a scan that did not finish is never green |
| `report` | only on the schedule, or on demand with `report` ticked, and only when `list` or a `scan` job failed: `python .github/image_scan.py report` comments on the open issue labelled `image-scan` with the same title, or opens it. Two titles: _Weekly image scan: fixable vulnerabilities in what production runs_ and _Weekly image scan: could not complete_. It never closes or edits one. The only job in the repository with `issues: write` |

An issue gives the run's link, the release scanned and, per image, what was found
or which step failed: each fixable High or Critical with its severity, package,
installed and fixed versions, type and advisory (50 rows an image, then a count).
Every value is in a code span, so nothing from an image can mention anyone or
break the table. What to do with one: DEBUGGING.md, _The weekly image scan opened
an issue_. To be told, watch the repository's issues (GitHub, _Watch_, _Custom_,
_Issues_).

A ruleset on `main` refuses a merge until `ci`, `compat`, `compose`, `backup` and `catcher`
are green on the pull request's head, for everyone ([HANDOVER.md](HANDOVER.md#left-for-acksession)
says how to check that it is on). Reviews are the project's rule only
([AGENTS.md](../AGENTS.md), _Git and pull requests_): GitHub does not stop a merge without one.

A pull request opened in the browser starts from `.github/pull_request_template.md`.

Every action in the workflows is pinned by commit, with its version in a comment
(`actions/checkout@<40 hex> # v7.0.1`); `tests/test_supply_chain.py` fails on any
other form. Dependabot (`.github/dependabot.yml`) opens PRs, labelled `dependencies`,
for new versions of the Python packages (weekly, minor and patch together), the
base images (daily, one PR per image across every Dockerfile), the compose images
and the actions (weekly). Updates that are not security fixes wait 7 days. It
never offers Python 3.15 or a new Postgres or Redis major (each a deliberate move:
CI and the type checker, the data directory, Redis 8's licence), nor a new
`python-dateutil` major, nor `ruff`, whose
pin must equal the pre-commit hook's rev: bump both by hand. Its PRs carry its own
description, not the template, and are merged like any other once the required
checks are green.

To reproduce a CI failure, read the failing step's log in the pull request's
_Checks_ tab. When it passes locally and fails there, the difference is nearly
always an environment variable or a host name.

## Tests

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

## Mutation testing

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
