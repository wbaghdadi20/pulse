# Load test

How much load Pulse takes, what limited it, and what one fix changed.

**Organizations.** The seed and the users now work in one organization,
`loadtest`, under `/t/loadtest/`. Against `main` before organizations, five runs a
side on one machine with `make loadtest-compare`, tenancy serves 94% of the
requests a second on the monitor list, where the pass mark was 90%, and each
signed-in request makes one SQL statement more and takes about 0.75 ms more inside
Django (_Organizations: what entering a schema costs_, at the end).
The result below and everything from _Baseline_ to the end of _What I would look
at next_ was measured on D10, before organizations, with the URLs of then
(`/status`, `/monitors/`).

**Roles.** Since every member reads every monitor of the organization (ADR 0036),
the monitor list counts 500 monitors instead of the caller's 10, and pages through
them. Not measured again; `make loadtest-compare` against a commit before roles
measures it.

**Result (D10, before organizations).** With 50 concurrent users and 4 gunicorn workers Pulse served about
475 requests a second with no errors. The slowest endpoint was the uptime
query: each request made Postgres read about 8,200 pages to aggregate 8,600
rows. A covering index turned that into an index-only scan over about 50 pages.
The same test then ran at about 730 requests a second, and the p95 of the
uptime endpoint went from about 185 ms to about 100 ms.

## Setup

| | |
| --- | --- |
| Machine | AMD Ryzen 7 9700X (8 cores, 16 threads), 23 GB, Docker 29.9 in WSL2 |
| Pulse | the `runtime` image from the `Dockerfile`, gunicorn 26.2 with 4 sync workers, `DJANGO_DEBUG=false` |
| Services | `api`, `postgres` (16, default settings, `shared_buffers` 128 MB) and `redis`. `worker`, `deliveries`, `scheduler` and `beat` are stopped, so nothing writes while a test runs |
| Load | Locust 2.47, on the same machine, `-u 50 -r 5 -t 2m` against `http://localhost:8100` |

**The data.** A separate database, `pulse_loadtest`, filled by `loadtest/seed.py`:
one organization, `loadtest`, created the way signup creates one; 50 accounts that
are its members (the `member` role), each the contact of 10 monitors (in no team),
and an owner with none, who never logs in; a check every 5 minutes for 30
days (90 days for the 20 public monitors), 3 past incidents per public monitor.
Before organizations the same rows belonged to 50 accounts in one schema; all in
one organization, every table is as big as it was then. 4,666,100
checks, 547 MB with the index. The checks are inserted in time order, so one
monitor's rows are scattered among the others', as they are when Pulse writes
them itself. Seeded monitor by monitor they would sit on neighbouring pages and
every query for one monitor would look cheaper than it is.

**The load** (`loadtest/locustfile.py`). Each Locust user logs in once as its
own account, then:

| Share | Request | |
| --- | --- | --- |
| 70% | `GET /t/loadtest/status` | public, sent without a token |
| 20% | `GET /t/loadtest/monitors/` | the first 20 of the organization's 500 monitors: every member reads them all |
| 10% | `GET /t/loadtest/monitors/<id>/uptime/?days=30` | one of the account's own 10 monitors, picked at random (read once at the start with `?limit=10&offset=`) |

A user refreshes its tokens a minute before its access token expires (15 minutes
by default), one refresh at a time, so a run longer than that keeps its logins; a
run of two minutes never refreshes. A refused refresh counts as a failure, and the
user logs in again.

There is no pause between requests: a user sends the next one when the last one
is answered. Fifty users are fifty requests in flight, so requests per second
is what Pulse can serve, not how fast the users click.

**The rate limiter was turned up for these runs, and it was still on.** All
Locust users share one address, and the default of 60 requests a minute per
address would have answered 429 to nearly everything. `loadtest/compose.loadtest.yaml`
sets `PULSE_RATE_LIMIT_PER_MINUTE=6000` (the highest value Pulse accepts) and
`PULSE_NUM_PROXIES=1`, and each Locust user sends its own `X-Forwarded-For`
address, so each is counted as its own client. Every request still pays for the
limiter's Redis call. Both values are overrides in that Compose file only: `.env`
is not edited, and the normal stack runs with the defaults.

**Each configuration was run twice.** Tables show both runs as `first / second`.
Locust rounds percentiles above 100 ms to the nearest 10.

### Running it

Typed in the repository's root folder, in this order. Each `make` target prints
the commands it runs.

**1. Switch Pulse to load-test mode.**

```bash
make loadtest-up
```

It stops `worker`, `deliveries`, `scheduler` and `beat` and replaces `api` with the runtime image under
gunicorn, on the database `pulse_loadtest`. **From now until step 6, Pulse runs
no checks and sends no alerts.**

**2. Create and fill the load-test database.** Needed once per machine. Run
again, it finds the data and changes nothing.

```bash
make loadtest-seed
```

It ends with `50 members of loadtest, 500 monitors (20 public), 4666100 checks, 120 incidents`,
or with `Already seeded.` A `pulse_loadtest` filled before organizations stops it
with `Seeded before organizations: delete pulse_loadtest (LOADTEST.md, the last
command of The same by hand), then seed again.` Delete it with that command, then
run this step again. One filled before roles has 50 owners in one organization, and
its migration stops at `orgs.0007_membership_roles` with `could not create unique
index "uq_membership_one_owner"`: delete it the same way and run this step again.

**3. Run the test.** Two minutes. The first time it installs Locust first.

```bash
make loadtest
```

The table at the end has requests per second, the percentiles and the failures
per endpoint. Other numbers: `make loadtest USERS=100 RATE=10 DURATION=5m`.

**4. Optional: another number of gunicorn workers**, then step 3 again.
`{1|2|4|8|16}` are the values measured here; type one.

```bash
make loadtest-up WORKERS=8
make loadtest
```

**5. Optional: look at the query plan** of the uptime query on the seeded data.
_Finding the bottleneck_ below says how to read it.

```bash
make explain DB=pulse_loadtest ORG=loadtest MONITOR=123 DAYS=30
```

`ORG=loadtest` makes it look in that organization's schema, which is named after
its id (for example `org_2`): the target reads it from `organizations` first.

**6. Always last: back to development.** This undoes step 1: `api` is the
development server again, and `worker`, `deliveries`, `scheduler` and `beat` start.

```bash
make loadtest-down
```

If step 6 is forgotten, nothing is checked and no incident can open. `make
demo-ready` says so: `FAIL  api is in load-test mode. Run: make loadtest-down`.

Steps 2 and 3 first ask the running `api` container which database it uses, and
stop with `First: make loadtest-up` if it is not `pulse_loadtest`. The database
`pulse_loadtest` is not deleted by any of this; _The same by hand_ ends with how.

### The same by hand

What those targets do, for a machine without `make` or for reading. Every command
is typed on your machine, in the repository's root folder. Nothing is abbreviated:
each line can be pasted as it is. The steps here are numbered on their own.

How to read them:

- `docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml` means "Pulse
  as described by these two files, the second on top of the first". Naming the
  files also switches `compose.override.yaml` off, and that file is what turns
  `api` into the development server. Plain `docker compose` (no `-f`) is the
  development stack. For `up`, which creates containers, the difference decides
  what gets created. For `exec`, `logs` and `stop`, which act on containers that
  exist, both forms reach the same containers.
- `exec <service> <command>` runs `<command>` inside a container that is already
  running. `{api|worker|beat}` in a command means any one of those services
  works there, and you type one of them.
- `up -d --wait` starts containers in the background (`-d`) and returns once they
  are running and healthy (`--wait`). `--build` builds the image first.

**1. Stop what would write to the database during a test.** `worker` runs the
checks, `scheduler` claims them and `beat` schedules them. Skip this if they are
not running.

```bash
docker compose stop worker deliveries scheduler beat
```

**2. Start Pulse as it is tested.** This rebuilds `api` as the `runtime` image and
replaces the running `api` container with one that runs gunicorn with 4 workers,
`DJANGO_DEBUG=false`, and the database name `pulse_loadtest`. `postgres` and
`redis` are started if they are not running.

```bash
docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml up -d --build --wait api
```

**3. Create the empty database** (once). This runs `createdb` inside the
`postgres` container. The single quotes matter: they make `$POSTGRES_USER` be
read inside the container, where it is set, and not on your machine, where it is
not.

```bash
docker compose exec postgres sh -c 'createdb -U "$POSTGRES_USER" pulse_loadtest'
```

**4. Create the tables in it** (once). `manage.py migrate_all` runs inside the
`api` container, which is the one container pointed at `pulse_loadtest`. It
migrates the shared schema `public`, then creates and migrates the template schema
the seed's organization is copied from. Plain `migrate` skips the template, and the
seed would then fail.
Run from `worker` or `beat` it would migrate the development database.

```bash
docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml exec api python manage.py migrate_all
```

**5. Fill it** (once, about 30 seconds). `python manage.py shell` is Django's
Python prompt, inside the `api` container. `< loadtest/seed.py` feeds it the file
from your machine as if it were typed in, so the script runs with Django set up
and the image does not need to contain it. `-T` tells Docker there is no keyboard
attached: without it the command fails with "the input device is not a TTY".
Again `api` only.

```bash
docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml exec -T api python manage.py shell < loadtest/seed.py
```

It prints `50 members of loadtest, 500 monitors (20 public), 4666100 checks, 120 incidents`.
Run a second time it prints `Already seeded.` and changes nothing. Run against
any database but `pulse_loadtest` it prints `Not the load-test database` and
writes nothing. On a `pulse_loadtest` filled before organizations it prints
`Seeded before organizations` and writes nothing: delete it (the last command
below) and start again at step 3.

**6. Install Locust** (once). It goes into its own virtualenv in `loadtest/.venv`,
on your machine and not in a container.

```bash
python3 -m venv loadtest/.venv
loadtest/.venv/bin/pip install -r loadtest/requirements.txt
```

**7. Run the test.** `-f` is the file that describes the users, `--headless`
means no web interface, `-u 50` is fifty users, `-r 5` starts five of them a
second, `-t 2m` stops after two minutes, `--host` is where the requests go: the
port `api` publishes on your machine.

```bash
loadtest/.venv/bin/locust -f loadtest/locustfile.py --headless -u 50 -r 5 -t 2m --host http://localhost:8100
```

The table it prints at the end has requests per second, the percentiles and the
failures per endpoint. In a second terminal, while it runs:

```bash
docker stats pulse-api-1 pulse-postgres-1 pulse-redis-1
```

**8. Another number of workers.** Same command as step 2 with `WEB_CONCURRENCY`
set in front, which replaces the `api` container with one running that many
gunicorn workers. `{1|2|4|8|16}` are the values measured here. Then step 7 again.

```bash
WEB_CONCURRENCY=8 docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml up -d --wait api
```

**9. Look at a query plan.** This opens `psql` inside the `postgres` container on
the load-test database. The monitors and checks are in the organization's schema,
named after its id: first type
`SELECT set_config('search_path', schema_name, false) FROM organizations WHERE slug = 'loadtest';`,
which prints the schema and puts it on the search path. Then paste a query after
`EXPLAIN (ANALYZE, BUFFERS)`, and leave with `\q`.

```bash
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d pulse_loadtest'
```

**10. Back to the development stack.** Without `-f`, `compose.override.yaml`
applies again: `api` is rebuilt as the development image and replaced, and
`worker`, `deliveries`, `scheduler` and `beat` start. The load-test database stays where it is.

```bash
docker compose up -d --build --wait
```

To delete the load-test database afterwards (about 550 MB):

```bash
docker compose exec postgres sh -c 'dropdb -U "$POSTGRES_USER" pulse_loadtest'
```

## Baseline

| Endpoint | Requests/s | p50 (ms) | p95 (ms) | p99 (ms) | Errors |
| --- | --- | --- | --- | --- | --- |
| `GET /status` | 337 / 326 | 91 / 95 | 140 / 140 | 170 / 180 | 0 |
| `GET /monitors/` | 98 / 92 | 100 / 110 | 150 / 150 | 180 / 200 | 0 |
| `GET /monitors/<id>/uptime/?days=30` | 48 / 47 | 130 / 140 | 180 / 190 | 210 / 230 | 0 |
| **All** | **484 / 465** | 97 / 100 | 150 / 160 | 190 / 200 | **0** |

57,582 and 55,382 requests. The 50 logins at the start are not in the mix: they
took about 140 ms at p50, most of it the Argon2 password hash doing its job.

## Finding the bottleneck

The slowest endpoint by p95 is uptime. But the three endpoints are oddly close:
a status page that is one Redis read should not take 91 ms.

### 1. Where the time goes: waiting, not working

D9's request log has a `duration_ms` for every request, measured inside Django.
Next to what Locust measured from outside (first baseline run, p50):

| Endpoint | Inside Django | Seen by the client | Difference |
| --- | --- | --- | --- |
| `GET /status` | 1 ms | 91 ms | 90 ms |
| `GET /monitors/` | 12 ms | 100 ms | 88 ms |
| `GET /monitors/<id>/uptime/` | 42 ms | 130 ms | 88 ms |

Every request waits about 90 ms before a worker picks it up. Four sync workers
serve four requests at a time, and the other 46 wait in line. So what limits
throughput is how long the workers are busy, and the question becomes which
requests keep them busy. Per 100 requests of the mix:

| Endpoint | Requests | Time each | Worker time | Share |
| --- | --- | --- | --- | --- |
| `GET /status` | 70 | 1 ms | 70 ms | 9% |
| `GET /monitors/` | 20 | 12 ms | 240 ms | 32% |
| `GET /monitors/<id>/uptime/` | 10 | 43 ms | 430 ms | 58% |

One request in ten takes more than half of all worker time. Everyone else's
p95 is mostly time spent queueing behind uptime requests.

### 2. Not an N+1

The SQL each endpoint runs, counted with Django's `CaptureQueriesContext`:

| Endpoint | Queries | |
| --- | --- | --- |
| `GET /status` | 0 | served from the cache; 4 when the cache is empty |
| `GET /monitors/` | 3 | the token's user, the count, the page |
| `GET /monitors/<id>/uptime/` | 3 | the token's user, the monitor, the aggregate |

None of these grows with the number of monitors or checks. The list was an N+1
once and was fixed on D3 ([ADR 0012](docs/adr/0012-latest-check-without-n-plus-one.md)).
Tests held all three numbers on D10 (`tests/monitors/test_latest_check.py`,
`test_status_page.py`, `test_uptime_query.py`). Today's counts, with
organizations: _Organizations: what entering a schema costs_.

Timed alone on an idle database, the uptime request's three queries took 1 ms,
under 1 ms and 7 ms. It is one query, not many.

### 3. `EXPLAIN (ANALYZE, BUFFERS)` on that query

```
Aggregate  (actual time=57.025..57.027 rows=1 loops=1)
  Buffers: shared hit=3080 read=5136
  ->  Bitmap Heap Scan on checks  (actual time=5.327..54.188 rows=8639 loops=1)
        Recheck Cond: ((monitor_id = 123) AND (checked_at > (now() - '30 days'::interval)))
        Heap Blocks: exact=8143
        Buffers: shared hit=3072 read=5136
        ->  Bitmap Index Scan on checks_monitor_checked_idx  (actual time=2.893..2.894 rows=8639 loops=1)
              Index Cond: ((monitor_id = 123) AND (checked_at > (now() - '30 days'::interval)))
              Buffers: shared hit=4 read=61
Execution Time: 57.198 ms
```

The index does its part in 3 ms: 8,639 matching entries on 61 pages. Then
Postgres fetches each row from the table to read `ok` and `latency_ms`, and the
8,639 rows are on 8,143 different pages, because a monitor's checks arrive five
minutes apart with every other monitor's checks in between. That is 64 MB of
table read to produce three numbers. `shared_buffers` is 128 MB, so two
concurrent uptime requests push each other's pages out (`read=5136`: most pages
were not in Postgres's cache).

### 4. `docker stats` during the run

| Container | CPU, baseline (average of 59 samples per run) |
| --- | --- |
| `postgres` | 273% / 276% |
| `api` | 184% / 181% |
| `redis` | 7% / 7% |

Postgres uses more CPU than the four API workers together. The workers are
mostly waiting for it.

**The bottleneck:** the uptime aggregate reads one table page per check.

## The fix

One change: the index on `checks (monitor_id, checked_at)` now also carries
`ok` and `latency_ms` (`INCLUDE`), the only two columns the query aggregates,
and the query counts `*` instead of `id`. Postgres can then answer from the
index alone, where one monitor's entries are next to each other
(migration `0011`, [ADR 0022](docs/adr/0022-uptime-covering-index.md)).

```
Aggregate  (actual time=1.463..1.464 rows=1 loops=1)
  Buffers: shared hit=11 read=50
  ->  Index Only Scan using checks_monitor_checked_cover on checks  (actual time=0.052..0.628 rows=8639 loops=1)
        Index Cond: ((monitor_id = 123) AND (checked_at > (now() - '30 days'::interval)))
        Heap Fetches: 2
        Buffers: shared hit=3 read=50
Execution Time: 1.519 ms
```

8,216 pages became 61, and 57 ms became 1.5 ms.

## After

The same test, the same data, the same 4 workers. Nothing else changed.

| Endpoint | Requests/s before | after | p50 before (ms) | after | p95 before (ms) | after | Errors |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `GET /status` | 337 / 326 | 491 / 528 | 91 / 95 | 64 / 60 | 140 / 140 | 93 / 80 | 0 |
| `GET /monitors/` | 98 / 92 | 142 / 150 | 100 / 110 | 75 / 71 | 150 / 150 | 110 / 92 | 0 |
| `GET /monitors/<id>/uptime/?days=30` | 48 / 47 | 70 / 75 | 130 / 140 | 76 / 72 | 180 / 190 | 110 / 93 | 0 |
| **All** | **484 / 465** | **703 / 754** | 97 / 100 | 67 / 63 | 150 / 160 | 100 / 86 | **0** |

p99 over all requests went from 190 / 200 ms to 130 / 100 ms.

| | Before | After |
| --- | --- | --- |
| Uptime request inside Django, p50 | 42 / 44 ms | 13 / 13 ms |
| Uptime request inside Django, p95 | 53 / 55 ms | 18 / 16 ms |
| `postgres` CPU | 273% / 276% | 155% / 157% |
| `api` CPU | 184% / 181% | 277% / 285% |

About 54% more requests a second. The status page and the monitor list got
faster without being touched, because they wait in a shorter line. The worker
time per 100 requests fell from 740 ms to about 440 ms, which predicts 68% more
throughput. The rest went to the next limit: the API's own CPU, now above
Postgres's.

Two things the after numbers do not show:

- **The table was freshly vacuumed and nothing wrote to it.** An index-only
  scan skips the table only for pages Postgres knows are visible to everyone,
  which `VACUUM` records. Rows written since the last vacuum are still fetched
  from the table. Measured: with one more day of checks inserted and no
  vacuum, the same query fetched that day's 290 rows from the table and read
  343 pages instead of 50, still in 1.4 ms. By default autovacuum visits a
  table that only receives inserts once the new rows reach 20% of it, here six
  and a half days of checks. So in the worst case about a fifth of a 30-day
  window is fetched from the table: 1,900 pages, not 8,143.
- **The index is not free.** Built fresh on this data it is 180 MB where the
  old one would be 140 MB, and every check written adds a wider entry. Writes
  were not part of this test.

## Worker count

The same test on the fixed code, changing only `WEB_CONCURRENCY`. 2 and 16 were
run once.

| Workers | Requests/s | Against 1 worker | p50 (ms) | p95 (ms) | `/monitors/` inside Django, p50 | `api` CPU | `postgres` CPU |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 235 / 222 | 1.0× | 210 / 220 | 270 / 290 | 10 ms | 71% | 40% |
| 2 | 422 | 1.8× | 110 | 150 | 11 ms | 141% | 80% |
| 4 | 703 / 754 | 3.2× | 67 / 63 | 100 / 86 | 12 ms | 281% | 156% |
| 8 | 1,119 / 1,085 | 4.8× | 42 / 43 | 62 / 65 | 15 ms | 522% | 270% |
| 16 | 1,124 | 4.9× | 34 | 120 | 20 ms | 587% | 289% |

Throughput does not grow in a straight line: eight workers give 4.8 times one
worker, not 8, and sixteen give no more than eight with a p95 twice as long.

- **The workers share what they wait for.** Each worker is its own process, but
  they all use one Postgres. The column "inside Django" is the same request
  doing the same three queries, and it takes longer the more workers there are:
  10 ms with one, 20 ms with sixteen. Each added worker makes the others a
  little slower, so the gain per worker shrinks.
- **The machine has 8 cores, and everything runs on it.** With 8 workers the
  API uses 5.2 cores and Postgres 2.7, and Locust (0.7 of a core) and Docker's
  port forwarding come on top: more than 8. The machine was 78% busy across its
  16 hardware threads. Workers 9 to 16 have no core to run on, so they take
  turns: the same requests a second, and a longer tail while they wait for CPU
  instead of waiting in gunicorn's queue.
- **Sync workers are busy for the whole request**, including the time they wait
  for Postgres to answer. More workers than cores still helps for that reason,
  up to the point where the cores themselves are full. gunicorn's own
  suggestion of `2 × cores + 1` assumes the machine runs nothing else.

On this machine 8 workers are worth having and 16 are not. On a server where
`api` has its own cores and Postgres is elsewhere the number is different, and
it would be found the same way: this test, twice per value.

## What I would look at next

In the order I would try them, one at a time, each with this same test.

1. **A database connection per request.** Django opens a new Postgres
   connection for every request and closes it afterwards (`CONN_MAX_AGE` is 0).
   Opening one took 4.9 ms when measured alone. The monitor list's three queries
   take 4.7 ms on a connection that is already open, and 12 ms in the test. At
   730 requests a second that is about 220 new Postgres processes a second, and
   it is probably why Postgres still uses 1.5 cores for queries that now take
   about a millisecond. `CONN_MAX_AGE` with `CONN_HEALTH_CHECKS` keeps one
   connection per worker. Expected: the two logged-in endpoints close to twice
   as fast inside Django. Not done here: one fix per test.
2. **The queue in front of the workers.** After the fix a status page request
   still takes 1 ms inside Django and 60 ms for the client. Threads in each
   worker (`gthread`) would let a worker take another request while one waits
   for Postgres, and a proxy in front could serve `/status` itself for a few
   seconds at a time.
3. **The status page when its cache is empty.** Its 90-day aggregate takes
   130 ms on this data. Every 15 seconds the cached page expires, and every
   worker that misses at that moment rebuilds it (a known limit in
   `ARCHITECTURE.md`). It is part of the p99 and the maximum above.
4. **Autovacuum on `checks`.** A lower `autovacuum_vacuum_insert_scale_factor`
   for this one table keeps the index-only scan from going back to the table
   for recent rows.
5. **The table itself.** The uptime query still reads every check in its
   window, and `checks` grows for ever. Hourly roll-ups and deleting old raw
   rows change both ([ADR 0022](docs/adr/0022-uptime-covering-index.md),
   option 3).

What this test does not say:

- Locust, Postgres and Pulse shared one machine, so they competed for the same
  cores. Locust itself used 67% of one core at 1,100 requests a second, under
  the 90% at which it warns that it is the limit.
- Nothing wrote to the database during a run. With `worker` running, checks are
  inserted while the reads happen.
- One size of data, 50 users, two minutes. It does not show what happens at ten
  times the checks, or after a day.
- Requests went through Docker's port forwarding on `localhost`, not a real
  network.

## Comparing two commits

The same load against two commits, one after the other, on one machine, so that a
change can be measured against the commit before it. The cost of organizations in
the next section was measured this way. It does not use the development stack or its databases,
`pulse_loadtest` included: each commit runs as its own Compose project,
`pulse-compare-base` and `pulse-compare-head`, from `loadtest/compose.compare.yaml`,
with its own Postgres, Redis and `api` on `127.0.0.1:18101` and `127.0.0.1:18102`.
Both get the same settings and the same Postgres; only the `api` image differs.

What `make loadtest-compare` does, through `loadtest/compare.py`:

- **Builds each commit's `runtime` image from git** (`git archive` of the commit),
  so uncommitted changes are not measured. `BASE` and `HEAD` are any git names
  for a commit: a branch, a tag, a SHA.
- **Prepares each side:** a new, empty Postgres; `manage.py migrate`, or
  `migrate_all` from organizations on; that commit's own `loadtest/seed.py` (the
  same 4,666,100 checks on both sides, in one organization from organizations
  on); `vacuumdb --analyze`, so both index-only scans skip the table. Then it stops
  that side. It counts what the seed made in the organization `loadtest`'s schema,
  read from `organizations` by slug (named after the organization's id since ADR
  0033); a commit without `public.organizations` has everything in `public`.
- **Runs one side at a time, alternating:** base, head, base, head, `RUNS` runs
  each. Before a run the other side is stopped, so only one stack is ever loaded,
  and it waits until the machine is quiet: for two minutes in a row, the 1-minute
  load average under `QUIET`, 3.5 by default, and no other container above 10% of
  a core (it gives up after 30 minutes). The gate is the same for both sides. 3.5 sits just above what this
  machine shows with nothing of the comparison running (about 3: editors, other
  sessions, idle CI runners of another project); on a machine with nothing else
  on it, a lower `QUIET` gives steadier numbers. A run starts its side, starts 50 users at 5 a second (each logs in), waits a
  30-second warm-up, then counts 2 minutes, then stops the side. Logins, ramp-up
  and warm-up are not counted.
- **Sets a pair aside when something else was busy:** through each run it samples
  the CPU of every other container on the machine every few seconds. If one of
  them went over 10% of a core, that run and its pair are kept in the file, marked
  set aside, not counted, and the pair is run again.
- **The load is mostly signed in:** `loadtest/locustfile_compare.py` sends 45%
  monitor lists, 45% uptime over 30 days and 10% status pages, the same on both
  sides (from organizations on, under `/t/loadtest`). Signed-in requests are what
  entering a schema changes. `make loadtest` keeps D10's mix, 70% status pages.
- **Writes everything to `loadtest/results/<base>-<head>.json`** (the two short
  SHAs): both commits, the machine (CPU, RAM, kernel, Docker), Postgres's version
  and memory settings, gunicorn's workers and Django's `CONN_MAX_AGE`, what each
  seed made and how many organizations, the mix, users, warm-up and duration, and
  for each run and endpoint: requests a second, p50, p95 and p99, failures, the
  mean time inside Django from `api`'s request log, the load average when the wait
  ended, at the start and at the end, and every running container's CPU just
  before and right at the end.
- **Prints a report:** the setup, every run, then each side's mean, lowest and
  highest requests a second, and whether the difference between the means is
  smaller than the larger run-to-run spread; the latency and the time inside
  Django the same way. Locust keeps percentiles from 100 ms up only to the nearest
  10 ms, so small differences show in the mean, not in p50.
- **Refuses what would mix two comparisons:** `prepare` stops while another
  comparison's containers exist, and a run stops if its database is not the one
  prepared for that results file, if the Locust file, the Compose file or
  `compare.py` changed since `prepare`, or if an endpoint got no requests. A run
  with failed requests is kept: they are its error rate.

The steps, typed in the repository's root folder:

**1. Optional: stop what else uses the CPU,** for steadier numbers. Every other
load on the machine (a test suite, a build) shows up in the runs as noise. Undo:
`make up`.

```bash
make down
```

**2. Measure.** About 50 minutes for 5 runs a side, more on a busy machine. It
prints each run as it ends and the report at the end. Locust is installed first
if it is not yet. `BASE=main` and `HEAD=HEAD` are the defaults; `RUNS=5`,
`USERS=50`, `RATE=5`, `WARMUP=30s`, `DURATION=2m`, `WORKERS=4` and `QUIET=3.5` are
the others, the same for every run of both sides. Undo: `make
loadtest-compare-down` (step 3).

```bash
make loadtest-compare BASE=main HEAD=HEAD
```

It refuses to start when its results file already exists: one file is one
comparison. To measure the same two commits again, give it another name, such as
`RESULTS=loadtest/results/<base>-<head>-2.json`.

**3. Only if step 2 stopped halfway.** Either carry on where it stopped: the runs
left, the report, then the clean-up. `<base>-<head>` is the file name step 2
printed after `Prepared:`, such as `2631053-58732c3`.

```bash
make loadtest-compare-continue RESULTS=loadtest/results/<base>-<head>.json
```

Or give up on it: this removes both sides' containers, their databases and their
images (step 2 does this itself when it finishes). Then delete the results file it
left, `loadtest/results/<base>-<head>.json`, so that step 2 can start again.

```bash
make loadtest-compare-down
```

**The same in parts**, for a session that cannot wait 50 minutes in one go. Each
target does one part of step 2, in this order:

```bash
make loadtest-compare-prepare BASE=main HEAD=HEAD
make loadtest-compare-run RESULTS=loadtest/results/<base>-<head>.json
make loadtest-compare-report RESULTS=loadtest/results/<base>-<head>.json
make loadtest-compare-down
```

`loadtest-compare-prepare` prints the results file's name after `Prepared:`; type
that name where `<base>-<head>` stands. `loadtest-compare-run` does the next run
only (base or head, whichever is due); type it once per run, 10 times for 5 runs a
side. `RESULTS` names the file, because `HEAD` may have moved since the first part.

## Organizations: what entering a schema costs

Since organizations, a request under `/t/<slug>/` first sets Postgres's
`search_path` to the organization's schema
([ADR 0026](docs/adr/0026-schema-per-tenant.md)). That is one statement more per
request. The pass marks, fixed before measuring: `GET /t/<slug>/monitors/` at
least 90% of `main`'s requests a second, and at most one statement more per
request.

**How it was measured:** `make loadtest-compare BASE=main HEAD=HEAD`
(_Comparing two commits_, above), on 2026-11-25 between 16:50 and 19:50 local
time. The raw numbers of every run, and the conditions, are in
[`loadtest/results/2631053-9aa80e7.json`](loadtest/results/2631053-9aa80e7.json);
`make loadtest-compare-report RESULTS=loadtest/results/2631053-9aa80e7.json`
prints them as tables.

| | |
| --- | --- |
| Commits | base `main` at `2631053`; head `9aa80e7`, the commit that added the comparison (its application code is that of `93dcc45`). Both are from before the branch's history was tidied and are on no branch or tag, so they may disappear; their code still had a list of allowed origins per organization on the status API, since replaced by `*`, which reads nothing (ADR 0027). The request path as merged was measured on 2026-11-27 (_Organizations identified by id: the slug cache, measured_, below) |
| Machine | AMD Ryzen 7 9700X, 8 cores, 16 threads, 23.5 GB, Docker 29.9 in WSL2 |
| Database | Postgres 16.15, default settings (`shared_buffers` 128 MB, `max_connections` 100), its own per side; `vacuumdb --analyze` after the seed |
| Workers | gunicorn 26.2, 4 sync workers, 1 thread each; Django's `CONN_MAX_AGE` 0, so a connection per request; Python 3.14, Django 6.1 |
| Data | each side's own seed: 50 accounts, 500 monitors (20 public), 4,666,100 checks, 120 incidents; no organization on `main`, one (`loadtest`) on the branch |
| Load | 50 users, started 5 a second, no pause; 45% monitor list, 45% uptime over 30 days, 10% status page; Locust 2.47 |
| Each run | 30 s warm-up, then 2 minutes counted; 5 counted runs per side, base then head, the other side stopped |
| Gate | before each run, the 1-minute load average under 3.5 for 2 minutes in a row and no other container above 10% of a core. With nothing of the comparison running this machine sits at about 3 (editors, other sessions, another project's CI runners). During counted runs the busiest other container peaked at 9% of a core at most |

Four runs were set aside and their pairs run again: in three, other containers
on the machine went up to 42 to 115% of a core during the run; the fourth was the
base run of one of those pairs. They are in the results file, marked, and not in
the numbers below. No request failed in any run, counted or set aside: 0 errors in
214,815 requests on `main` and 202,356 on the branch.

**Every counted pair**, requests a second over all requests, in the order they
ran:

| Pair | `main` | tenancy | tenancy against `main` | Monitor list: `main` | tenancy | against `main` |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 366.3 | 340.4 | 92.9% | 163.1 | 152.8 | 93.7% |
| 2 | 354.6 | 335.2 | 94.5% | 159.8 | 151.0 | 94.5% |
| 3 | 362.8 | 341.1 | 94.0% | 161.8 | 153.5 | 94.9% |
| 4 | 357.3 | 328.7 | 92.0% | 162.6 | 148.6 | 91.4% |
| 5 | 349.2 | 341.1 | 97.7% | 156.8 | 152.6 | 97.3% |

**Over the five runs of each side:** mean, then lowest to highest, then the spread
(highest minus lowest, as a share of the mean).

| Endpoint | Requests/s, `main` | tenancy | tenancy against `main` | Difference of the means | Larger spread |
| --- | --- | --- | --- | --- | --- |
| `GET /monitors/` | 160.8 (156.8 to 163.1, 3.9%) | 151.7 (148.6 to 153.5, 3.2%) | **94.3%** | 9.1 | 6.3 |
| `GET /monitors/<id>/uptime/?days=30` | 161.3 (157.4 to 167.1, 6.0%) | 152.1 (148.1 to 154.6, 4.3%) | 94.3% | 9.2 | 9.7 |
| `GET /status` | 35.9 (34.8 to 37.3, 7.0%) | 33.5 (32.0 to 34.1, 6.3%) | 93.2% | 2.4 | 2.5 |
| **All** | **358.0** (349.2 to 366.3, 4.8%) | **337.3** (328.7 to 341.1, 3.7%) | **94.2%** | 20.7 | 17.1 |

The paths are `main`'s; tenancy's start with `/t/loadtest`. "Larger spread" is
the larger of the two sides' highest minus lowest, in requests a second.

| Over all requests, ms | `main` | tenancy |
| --- | --- | --- |
| mean | 139.6 (136 to 143) | 148.2 (146 to 152) |
| p50 | 132 (130 to 140) | 142 (140 to 150) |
| p95 | 182 (160 to 230) | 180 (180 to 180) |
| p99 | 218 (180 to 330) | 194 (190 to 200) |

Locust keeps percentiles from 100 ms up only to the nearest 10 ms, so the mean
shows the difference better than p50. `main`'s higher p95 and p99 come from one
run (its fifth, 230 and 330 ms); its other four were 160 to 180 ms and 180 to
200 ms.

| Inside Django, mean per request | `main` | tenancy | More |
| --- | --- | --- | --- |
| `GET /monitors/` | 10.64 ms (10.37 to 10.89) | 11.43 ms (11.30 to 11.70) | 0.79 ms |
| uptime, 30 days | 12.01 ms (11.73 to 12.27) | 12.73 ms (12.60 to 13.02) | 0.72 ms |
| `GET /status` (cached) | 1.45 ms (1.42 to 1.49) | 1.45 ms (1.39 to 1.51) | 0 |

**What the numbers say.** Tenancy served 94% of `main`'s requests a second, over
all requests and on the monitor list. That difference is larger than the
run-to-run spread for the monitor list and for all requests together: every pair
was below `main`, from 91.4% to 97.3% on the monitor list. So it is a measured
cost, not noise. For the uptime request and the status page alone the difference
is about as large as their spread.

**Where the time goes.** Inside Django a signed-in request took about 0.75 ms more
(0.79 ms for the list, 0.72 ms for uptime), and the cached status page, which goes
through the same tenant middleware but asks the database nothing, took the same.
The 4 workers are the limit (requests wait for a free one), so throughput follows
the workers' time per request. Per 100 requests of the mix that time is 1,034 ms
on `main` and 1,102 ms on tenancy, which predicts 93.8% of the throughput; 94.2%
was measured. So the time inside Django accounts for the whole difference. Two
things changed for a signed-in request: the `SET search_path` round trip, and the
token's user now read with its membership and organization (one query with two
joins, where `main` reads the user alone). These runs do not split the 0.75 ms
between the two.

**Against the first measurement.** The comparison made by hand for this pull
request (two runs a side, both stacks up together, a 15-second warm-up, 70% status
pages) found 97% and 0.6 ms. That mix was mostly cached status pages, which cost
tenancy nothing, so it diluted the difference, and two runs with both stacks up
could not show how much runs vary. The numbers above replace it.

These numbers are not comparable with D10's: another mix, another day.

**Statements per request**, with the slug already known to the process (the first
request for a slug in each gunicorn worker adds 2: a `SET` to `public`, and the
look-up of the slug's schema there):

| Request | `main` | tenancy |
| --- | --- | --- |
| `GET /monitors/` | 3: the token's user, COUNT, the page | 4: the `SET`, the user with the membership, COUNT, the page |
| `GET /monitors/<id>/uptime/` (7 days) | 3: the user, the monitor, the aggregate | 4 |
| `GET /monitors/<id>/uptime/?days=30` | 4: also how far the roll-up got, for a window longer than the raw checks' 7 days; 6 once hours are rolled up | 5; 7 once hours are rolled up |
| `GET /status`, cached | 0 | 0 |

`tests/orgs/test_tenancy.py` holds these: for each request it checks `main`'s
statements, the `SET` first, and no other `SET`. The 30-day uptime made 3 on D10,
before the roll-up existed (_Finding the bottleneck_, 2).

**Verdict.** Both marks hold: 94% of `main`'s requests a second on the monitor
list (the mark was 90%; the lowest pair was 91.4%), and one statement more per
signed-in request, none for the cached status page. Tenancy can go to `main`.

Not measured here: data spread over many organizations (one organization holds
everything, so the tables are as big as before), and kept database connections,
where one connection serves many organizations and the `SET` is still needed
(the Performance task).

## Organizations identified by id: the slug cache, measured

Schemas are named after the organization's id since
[ADR 0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md), and the API
process keeps a slug's route (id, public id, schema) for at most 300 s. The ticket
asked for the request path measured twice against `main`: with that cache, and
without it, where the lookup is made in the statement that sets the search path,
so the monitor list stays at 4 statements. The cache was to go only if the variant
without it could be built and its runs were within the spread of the runs with it.

**With the cache, against `main`:** `make loadtest-compare BASE=main HEAD=34470e9`,
`34470e9` being this change before its commits were tidied (never pushed; its
request path is the merged one's, and its application code differs from the commit
`feat(orgs): schemas are named after ids; the slug is only the name in URLs` only in
the rename migration's refusals and one error message), the setup of _Organizations: what entering a schema costs_ above (same machine,
seed, load and gate), on 2026-11-27 from 16:30 to 17:13 UTC. Raw numbers:
[`loadtest/results/2631053-34470e9.json`](loadtest/results/2631053-34470e9.json).
**3 clean pairs, set-aside runs listed and excluded; pairs below the brief's 5
because another project's CI kept the machine busy.** From 17:13 to 19:15 UTC every
run was set aside: another project's CI containers went to 12 to 20% of a core
during each run and `main` fell from about 360 to 190 to 270 requests a second, so
those 15 runs (all `main`'s, as the tool runs a set-aside pair's base again) are in
the file, marked, and in none of the numbers below. No request failed in any run.

| Pair | `main`, all | head, all | head against `main` | `main`, monitor list | head | against `main` |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 362.8 | 333.8 | 92.0% | 164.6 | 149.8 | 91.0% |
| 2 | 356.7 | 333.1 | 93.4% | 159.8 | 148.9 | 93.2% |
| 3 | 357.4 | 345.7 | 96.7% | 160.9 | 155.5 | 96.6% |

| Endpoint, requests/s | `main` | head | head against `main` |
| --- | --- | --- | --- |
| `GET /monitors/` | 161.8 (159.8 to 164.6, 3.0%) | 151.4 (148.9 to 155.5, 4.4%) | **93.6%** |
| uptime, 30 days | 161.4 (160.5 to 161.9, 0.9%) | 152.1 (150.4 to 155.4, 3.3%) | 94.2% |
| `GET /status` | 35.8 (35.1 to 36.3, 3.3%) | 34.0 (33.4 to 34.8, 4.1%) | 94.9% |
| **All** | **359.0** (356.7 to 362.8, 1.7%) | **337.5** (333.1 to 345.7, 3.7%) | **94.0%** |

| Inside Django, mean per request | `main` | head | More |
| --- | --- | --- | --- |
| `GET /monitors/` | 10.60 ms | 11.48 ms | 0.88 ms |
| uptime, 30 days | 11.99 ms | 12.70 ms | 0.71 ms |
| `GET /status` (cached) | 1.44 ms | 1.46 ms | 0.02 ms |

The same as tenancy before this change (94.3% and 0.75 ms above): naming schemas
after ids, the public id and the cache's time limit cost the request path nothing
measurable. Both pass marks hold: 93.6% against the 90% mark, and one statement
more per signed-in request (the monitor list 4 against 3).

**Without the cache.** The variant was built (a measurement-only commit, not
merged): the middleware sends
`SELECT o.id, o.public_id, o.schema_name, set_config('search_path', format('%I, public', o.schema_name), false) FROM public.organizations o WHERE o.slug = %s AND o.schema_name <> 'public'`
in place of django-tenants' `SET search_path`, and tells the library the path is
set through its private attributes (`_setting_search_path`,
`search_path_set_schemas`). The monitor list stays at 4 statements. A cached status
page, which asked the database nothing, now asks this one: 1 statement where
`main` and the cache have 0.

Its load-test comparison against the cache (`make loadtest-compare BASE=<the
commit with the cache> HEAD=<the variant's commit>`, the first being
`$(git log -1 --format=%h --fixed-strings --grep='feat(orgs): schemas are named after ids')`
today) never got a
clean pair: every
run from 19:18 UTC on was set aside for the same CI noise, so no run of the variant
was even reached. **The deviation in method:** the variant was instead measured
against the cache with an interleaved benchmark that such noise cannot favour
either side in. One process (`api`'s image, the lane's Postgres 16 container, a new
connection per request as `CONN_MAX_AGE` 0 gives), Django's test client through the
whole middleware stack, one organization with 10 monitors; two clients, one per
middleware, sending the same request one after the other in a random order, 3,000
rounds per endpoint, run three times. Mean time per request, ms:

| Run | Monitor list, cache | no cache | More | Cached status page, cache | no cache | More |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 7.18 | 7.35 | 0.17 (2.4%) | 1.20 | 1.79 | 0.59 (49%) |
| 2 | 6.02 | 6.10 | 0.08 (1.3%) | 1.05 | 1.51 | 0.46 (44%) |
| 3 | 5.46 | 5.52 | 0.06 (1.1%) | 0.95 | 1.36 | 0.41 (43%) |

**The choice: the cache stays.** For the monitor list the variant is within the
noise (1 to 2.4% here, against a 4.4% spread in the load test). The cached status
page, the public endpoint that widgets poll, takes about 45% longer and asks the
database a statement it did not ask before, which breaks the ticket's "0 for a
cached status page"; and the variant leans on django-tenants internals that any
release could change. The cache's cost is that a process routes a slug on what it
read at most 300 s ago, which ADR 0033 bounds against the shortest hold of a slug.

## Fairness between organizations

What one organization's bad targets cost everyone else's checks and alerts
([ADR 0069](docs/adr/0069-fairness-between-organizations.md)): the whole pipeline of
two commits, one after the other, on one machine.

```bash
make loadtest-fairness BASE=main HEAD=HEAD PROCESSES=8     # on the host, in the checkout; undo below
make loadtest-fairness-down                                # removes its containers, databases, images and keys
```

It is a Compose project of its own, `pulse-fairness`
(`loadtest/compose.fairness.yaml`), with its own Postgres, Redis and targets, and
shares nothing with the development stack. `api` answers on `127.0.0.1:18110`.

- **The data:** 100 organizations of 20 monitors, one webhook each, and `noisy`, with
  up to 200 monitors and two webhooks. Every interval is 30 s and every `timeout_s`
  10 s: 67 checks a second for the 100. Seeding takes 4 to 7 minutes for each commit,
  once: later runs of the same commit copy its database.
- **A run** starts one commit's stack on a fresh copy and an empty Redis, spreads the
  due times over one interval, warms up, then measures (`--warm-up`, `--measure`). It first
  waits for a 1-minute load average under 4, and gives up after 30 minutes: on a busy
  machine the same commit gave numbers that said nothing about Pulse.
- **How late a check started** is `checked_at` minus the due time its monitor had, which
  a trigger notes whenever `next_check_at` moves on. That works for a commit that moves
  it at the claim and for one that moves it at the start.

| Scenario | The 100 organizations' targets | `noisy` |
| --- | --- | --- |
| `alone` | answer in 50 ms | no monitor runs |
| `hanging` | answer in 50 ms | 50 monitors on a target that never answers |
| `three-hanging` | answer in 50 ms, 98 organizations | as `hanging`, and two of the others hang too, counted with it |
| `three-hanging-30-s` | answer in 50 ms, 98 organizations | the same, every 60 s with a timeout of 30 s |
| `default-install` | answer in 50 ms, 75 organizations of 10 monitors: 25 checks a second | as `hanging` |
| `one-organization` | there is no other | 20 monitors that hang, and 180 that answer in 50 ms, counted as the others are |
| `refusing` | answer in 50 ms | 50 monitors on a port that refuses |
| `worker-killed` | answer in 50 ms | no monitor runs; 15 s into the measuring, `worker` is killed for 60 s. Measure 180 s |
| `flapping` | two minutes down, two up, out of step | 50 monitors that hang |
| `storm` | as `flapping` | 200 monitors on one target, which goes down as the warm-up starts, so that every incident opens 60 to 90 s later; healthy receivers |
| `storm-hanging-receivers` | as `flapping` | the same, and its receivers never answer: 400 deliveries wait |
| `storm-hanging-receivers-1000` | as `flapping` | the same with five receivers: 1,000 deliveries wait |

One scenario or several process counts:

```bash
python3 loadtest/fairness.py --commits main,HEAD --scenarios hanging,storm --workers 8,12 --results loadtest/results/fairness.jsonl
```

Each run is one line of JSON in the results file. One organization's share is the default;
another one: `PULSE_CHECKS_PER_ORGANIZATION=3 python3 loadtest/fairness.py ...`.

### Results, 2026-12-27: a share of 2, every process when alone

Every run: `loadtest/results/fairness-2026-12-27.jsonl`. The same machine and targets as
below; 1-minute load 1 to 10, the test itself included. During the first run (6.7 s) another
test ran on the machine, and one or two test processes ran beside runs 2 to 9 too. Main is
c842aed7. "This change" is 93fbeffc, before the rebase on v0.3.0; it was not measured
again since (ADR 0069, _The number_).

| Scenario | `worker` | Commit | p95 | Max | Checks/s | Gaps over 60 s |
| --- | --- | --- | --- | --- | --- | --- |
| `default-install`, four runs | 4 | this change | 6.7, 6.0, 6.3, 6.2 s | 9.3, 8.0, 10.3, 9.5 s | 25 of 25 | 0 |
| `three-hanging`, twice | 12 | this change | 5.3, 5.4 s | 7.4, 7.8 s | 66 of 65 | 0 |
| `three-hanging-30-s`, twice | 12 | this change | 5.2, 5.2 s | 7.5, 7.7 s | 65 of 65 | 0 |
| `one-organization`, twice: its 180 healthy monitors | 10 | this change | 4.4, 4.0 s | 5.3, 4.4 s | 6 of 6 | 0 |
| `storm`, twice | 8 | this change | 4.9, 4.7 s | 7.1, 6.1 s | 67 of 67 | 0 |
| `worker-killed`, twice | 8 | main | **31.3, 31.4 s** | **39.7, 39.9 s** | | **all** |
| | 8 | this change | **65.5, 65.8 s** | **72.7, 70.7 s** | | **all** |
| | 8 | the same, 1 message fetched ahead for each process, not 4 | **65.2, 66.1 s** | **71.5, 99.9 s** | | **all** |

- **The storm's alerts**: the others' first attempt came 2.0 s after the incident at p95 in both
  runs, 2.1 and 4.1 s at most; all 400 deliveries of `noisy` were sent.
- **The other targets were met in every run**: the monitor list's p95 was 19 to 27 ms (31 in
  the disturbed run), no statement and no lock wait took over 0.01 s, and no error line was logged.
- **`worker-killed` compares two ways of counting**: after the restart checks are on time again
  within 20 s with this change (45 s in one run with the variant), and after 101 s on main.
  Why, and what a kill costs: ADR 0069, _A killed worker_.

30 s of warm-up and 90 s measured; 60 and 120 for the timeouts of 30 s, 75 and 120 for the
storm, 30 and 180 for the killed worker.

### Results, 2026-12-26: a share of 5, at most half

Measured before the share became 2 (`PULSE_CHECKS_PER_ORGANIZATION`).

Every run: `loadtest/results/fairness-2026-12-26.jsonl`.

AMD Ryzen 7 9700X (16 threads), 24 GB, WSL2, Postgres 16, 1-minute load 2 to 7 (the test
itself included). `main` is 361286e5. "As built" is that change: at most 5 checks at once per
organization, and at most half of the processes. "Cap 5" and "cap 3" are the same change
with that number whatever the processes, measured before it was rebased on newer work on
reports and "check now", none of it in a check's path. The second run of each pair "as
built" has the last changes to how a check starts and is saved; the runs with 4 processes and
the storm "as built" don't. 90 s measured for each run after
30 s of warm-up; 120 s after 75 s for the storms. `deliveries` ran 4 processes.

How late the 100 organizations' checks started. Target: 10 s at p95, 30 s at most, and a
result for every monitor each interval + 30 s, so no gap over 60 s.

| Scenario | `worker` | Commit | p95 | Max | Checks/s, of 67 | Gaps over 60 s |
| --- | --- | --- | --- | --- | --- | --- |
| `alone` | 8 | main | 12.8 s | 15.0 s | 67 | 0 |
| | 8 | cap 5 | 4.7 s | 6.5 s | 67 | 0 |
| `hanging` | 4 | main | **37.1 s** | **39.8 s** | 50 | **270** |
| | 4 | as built (2) | **56.8 s** | **61.1 s** | 34 | **457** |
| | 4 | cap 5 | **75.0 s** | **78.6 s** | 24 | **1,312** |
| | 4 | cap 3 | **67.1 s** | **74.9 s** | 27 | **1,194** |
| | 8 | main, twice | **36.5, 36.9 s** | **39.7, 40.0 s** | 48, 43 | **531, 162** |
| | 8 | as built (4), twice | 9.5, 8.2 s | 14.2, 12.2 s | 66, 66 | 0, 0 |
| | 8 | cap 5, twice | **14.7, 16.9 s** | 21.8, 25.2 s | 63, 60 | 0, 0 |
| | 8 | cap 3, twice | 5.6, 5.6 s | 7.6, 7.7 s | 67, 67 | 0, 0 |
| | 10 | main | **36.1 s** | **39.8 s** | 41 | **331** |
| | 10 | as built (5), twice | 5.9, 5.6 s | 8.5, 7.8 s | 67, 67 | 0, 0 |
| | 10 | cap 5, twice | 5.6, 5.7 s | 8.3, 7.7 s | 67, 66 | 0, 0 |
| | 12 | main | **36.4 s** | **40.0 s** | 55 | **75** |
| | 12 | cap 5 | 4.8 s | 7.0 s | 66 | 0 |
| `refusing` | 8 | main | **12.8 s** | 15.4 s | 67 | 0 |
| | 8 | cap 5 | 4.8 s | 6.6 s | 66 | 0 |
| `flapping` | 8 | main | **36.8 s** | **39.9 s** | 44 | **323** |
| | 8 | cap 5 | **18.0 s** | 25.9 s | 60 | 0 |
| | 12 | cap 5 | 5.3 s | 7.7 s | 67 | 0 |
| `storm` | 8 | main | **12.7 s** | 15.2 s | 67 | 0 |
| | 8 | as built (4) | 4.7 s | 6.4 s | 67 | 0 |
| | 8 | cap 5 | 4.9 s | 7.0 s | 67 | 0 |
| | 12 | cap 5 | 4.6 s | 5.9 s | 67 | 0 |

**Bold**: a missed target. How soon the others were told of an incident, from its opening
to the first attempt (target: 15 s at p95; an alert with no attempt yet counts at its age):

| Scenario, 8 processes | Commit | p95 | Max | No attempt yet at the end | `noisy`'s deliveries |
| --- | --- | --- | --- | --- | --- |
| `storm` | main | 4.1 s | 8.3 s | 0 of 1,218 | 400 of 400 sent |
| | as built (4) | 2.1 s | 6.1 s | 0 of 1,155 | 400 of 400 sent |
| | cap 5 | 2.1 s | 4.2 s | 0 of 1,108 | 400 of 400 sent |
| `storm-hanging-receivers` | main | 10.9 s | 17.2 s | 31 of 1,203 | 398 pending, 2 being sent |
| | cap 5 | 9.2 s | 18.2 s | 42 of 1,154 | 398 pending, 2 being sent |
| `storm-hanging-receivers-1000` | cap 5 | **22.3 s** | 36.8 s | 103 of 1,114 | 998 pending, 2 being sent |

The other targets were met in every run: the monitor list's p95 was 19 to 27 ms,
within 20% of the 23 ms of `alone`; no lock wait and no statement took over 0.06 s; no error
line was logged.

What the misses mean:

- **One organization hanging needs more processes than the healthy ones' load plus its
  share**: 67 checks a second take 5 processes, so a share of 5 needs 10 in all. As
  built, 8 meet the target with little margin. How many to run: [OPERATIONS.md](docs/OPERATIONS.md#how-many-worker-processes). Hence also the
  share of at most half, for hosts with fewer ([ADR 0069](docs/adr/0069-fairness-between-organizations.md)).
- **4 processes are too few for this load, with or without a hanging organization.** With
  one, main served more checks (50 a second against 34), because it dropped the messages that
  waited longer than their interval, the hanging organization's among them; now they wait
  up to 10 minutes.
- **On main the checks start 13 s late with nobody hanging**: a tick every 10 s. It is
  now every 5 s.
- **Checks don't wait behind hanging receivers**: with 400 and 1,000 deliveries waiting they
  started 4.9 and 4.8 s late at p95, against 4.9 s with healthy receivers ("cap 5", 8
  processes, one run each). Deliveries have processes of their own.
- **Alerts wait behind another organization's hanging receivers, longer with more of its
  deliveries waiting.** Each waiting delivery is tried again every 2 s, only to learn that
  its organization has 2 on their way already. Main does the same; it is not fixed here.
  The cure: an attempt that ends queues the next delivery, and the waiting ones queue
  nothing.

What one check costs, with 3 processes always busy (`alone`, twice each): main 44.1 and
44.2 checks a second, this change 40.0 and 39.9, 9.5% fewer. (39.4 and 39.2 before the last
changes to how a check starts and is saved.)

One case crashed Postgres. Each run leaves its database, and after 19 of them their table
statistics had filled the 64 MB of `/dev/shm` that Docker gives a container. The load
test's Postgres has 1 GB since; the 9 cases that failed were run again.
