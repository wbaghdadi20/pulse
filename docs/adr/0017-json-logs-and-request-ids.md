# 17. JSON logs on stdout, and one id that follows a request into the worker

- Status: accepted, amended 2026-11-24 (Tenancy, "Background work per tenant"), 2026-11-27, 2026-12-25 and 2026-12-27 (below)
- Date: 2026-11-12 (D9)

## Context

Pulse runs as three kinds of process (api, worker, beat) that nobody can attach
a debugger to. Before D9 each wrote text in its own format: gunicorn's, Celery's,
Django's. Nothing tied the lines of one request together, and a request that
opens an incident continues in a worker, in another container.

## Options for the format

1. **Text lines.** Readable by eye. Searching "errors for monitor 5" means a
   regular expression per format.
2. **One JSON object per line, on stdout** (chosen), with python-json-logger. It is
   a `logging.Formatter`: every `logging` call in Pulse, Django, Celery and
   gunicorn already goes through one.
3. **structlog.** Bound loggers and processors, and a second way of logging next
   to the standard one the libraries keep using.

## Options for getting the id onto every line

1. **Pass it to every function that logs.** Every signature changes, and library
   code never gets it.
2. **`threading.local`.** Right for gunicorn's sync workers, wrong under asyncio.
3. **A `ContextVar` and a logging filter** (chosen). Code logs as before; the
   filter reads the variable. Correct per thread and per asyncio task.
4. **django-guid.** The same design, packaged. About forty lines here, and the
   mechanism is the point of the exercise.

## Options for the caller's `X-Request-ID`

1. **Ignore it, always generate.** A gateway's id can no longer be followed in.
2. **Accept anything.** An untrusted string in every log line and a response header.
3. **Accept 1 to 64 characters of `[A-Za-z0-9._-]`, otherwise generate** (chosen).
   Not cleaned up: a cleaned id matches nothing the caller has.

## Decision

- `core.logs.logging_config(level)` builds one `dictConfig`: a stdout handler, the
  JSON formatter (`time`, `level`, `logger`, `message`, plus any `extra`), and
  `ContextFilter` on the handler. On the handler because a logger's filters are
  skipped for records arriving from child loggers.
- Each process needed its own way in:
  - Django reads it as `LOGGING`. The `django` logger's own handlers are removed.
  - Celery replaces the root handlers when a worker starts. A receiver on
    `setup_logging` applies the config and stops that. `--quiet` drops the banner,
    which is printed, not logged.
  - gunicorn's master never loads Django; it gets the dict as `logconfig_dict`.
- `RequestIDMiddleware` is first in `MIDDLEWARE`: it picks the id, sets the
  variable, puts the id in the response header and logs `request finished` with
  method, path, status and `duration_ms`.
- The variable is cleared on `request_finished`, not when the middleware returns:
  Django logs its own line for a 4xx or 5xx after the middleware chain.
- gunicorn's access log and runserver's request line are off. Both are written
  where the id is no longer set.
- In a task the filter adds `task_id` and `task` from Celery's current task. The
  request needs a variable of ours because Django keeps no current request;
  Celery already keeps a current task.
- A task queued during a request takes the id in its message headers
  (`before_task_publish`); the worker sets the variable for the length of the task
  (`task_prerun`, `task_postrun`).
- Not logged: query strings, request headers, request bodies. The `request` object
  Django attaches to its records is dropped (its text form has the query string),
  and `httpx` logs from WARNING up (at INFO it logs each checked URL in full).

## Consequences

- `docker compose logs api worker | grep <id>` shows the request that opened
  an incident by hand and the alert delivery it caused.
- A task that beat queued has no request id. Its `task_id` is the handle.
- The id is for correlation, not identity: a caller that reuses one gets two
  requests under it.
- The worker's `Task ... received` line (none for a check since 2026-12-27, below) comes from its main process, outside any
  task, so the id is in `data.id` there and not in `task_id`.
- Still plain text: runserver's start-up banner (development only) and the
  Postgres and Redis containers.
- JSON is harder to read by eye. `docker compose logs --no-log-prefix api | jq` helps.
- `PULSE_LOG_LEVEL` applies to every logger. At DEBUG with `DJANGO_DEBUG=true`,
  Django logs SQL with its parameters, which are user data.

## Amended 2026-11-24 (Tenancy, "Background work per tenant")

With one schema per organization, a failing check in acme could not be told from
one in globex: the lines carried the request id only.

- A second `ContextVar`, `core.logs.organization`, holds the slug; `ContextFilter`
  adds it as `organization` when it is set. The slug, not the schema name: it is
  what customers and operators see in URLs. `orgs.slugs.slug_of` derives it from
  the schema name (`org_` removed, `_` back to `-`), so no query.

  > Replaced on 2026-11-27 by [ADR 0033](0033-organization-identity-and-slug-lifecycle.md):
  > lines carry the organization's public id and its slug, and `slug_of` is gone.
- Set by the tenant middleware for `/t/<slug>/`, by every task from the schema its
  message names (`orgs.worker.OrganizationTask`), and by `in_each_organization` for
  each pass, a pass's failure line included.
- Cleared with the request id: on `request_finished` (Django's 4xx line comes
  after the middleware) and in `task_postrun` (after Celery's line about the
  task). A pass of a loop, and a task run in place, put back what was there.
- Absent outside an organization. Never a member's email.

## Amended 2026-11-27: the organization by its public id and slug

The slug alone stops naming one organization once a purged organization's slug can
be given to another ([ADR 0033](0033-organization-identity-and-slug-lifecycle.md)):
a search by slug in a log store that keeps lines for months would mix the two.

- `core.logs.organization` now holds a `ServedOrganization`: the organization's
  public id and slug, and its schema name, which is not logged. `ContextFilter`
  writes the first two: `organization_id` (the public
  id, a string) and `organization` (the slug). Outside an organization, neither.
  Never the integer id or the schema name.
- Where the values come from: in a request, the tenant middleware's cache entry, no
  query; in a task, the organization row `OrganizationTask` reads at its start, by
  the id its schema name gives (one primary-key read; not the task library's cached
  tenant, which can be a minute old or have no slug); in a loop over organizations,
  each pass's row; work after a commit logs the value current when it was
  registered. `slug_of` is gone: the slug can no longer be derived from the schema.
- A failing organization in a loop is named `acme (<public id>)`.

Options: the slug only (as before), which mixes organizations once slugs are
reused; the integer id, which leaks a count and repeats across installations; the
public id only, unreadable for people; the public id and the slug, chosen. What it
costs: longer lines, and one indexed read at the start of every task.

**When to revisit:** if the per-task read shows in the worker's time (more than a
few percent of a check's duration), or if a log store's cost per line makes the
second field matter.

## Amended 2026-12-25: what the database and the HTTP client log

"Not logged: query strings, request headers, request bodies" held for Pulse's own lines only. Two others broke it:

- Postgres logs the whole statement of a refused write (`log_min_error_statement=error`, its default) and the row
  (`DETAIL`). The driver writes values into the statement, so a signup with a taken email left the password's argon2
  hash, and a monitor with a taken name its URL.
- httpcore, under httpx, logs the host called and the answer's headers at `DEBUG`: `Set-Cookie`, and a redirect's URL.
  It is now at `WARNING`, as httpx is.

| Option for Postgres | Gives | Costs |
| --- | --- | --- |
| Check for the duplicate before the insert | fewer refused writes | races still reach the constraint (ADR 0003), and other errors are not covered |
| Bind values on the server (psycopg's `server_side_binding`) | values are sent apart from the statement | a change to every query; the `DETAIL` line stays |
| `log_min_error_statement=panic` alone | no statement | a failed check still logs `Failing row contains (…)` |
| **That and `log_error_verbosity=terse`, in `compose.yaml`** (chosen) | one line per refusal, naming the constraint | no `DETAIL`, `HINT` or `CONTEXT` in the server's log: a deadlock no longer names its two statements there |

Known limits:
- A Postgres Pulse does not start keeps its own settings: docs/OPERATIONS.md has the list. Pulse does not check them.
- `terse` acts on the plain-text log only, which `compose.yaml` uses. A CSV or JSON log keeps the `DETAIL`.
- The error's first line stays. Postgres quotes a value in a few of them (`invalid input syntax for type integer:
  "abc"`); Pulse validates before it writes, so no secret is known to reach one.
- An error Pulse did not expect is logged with its traceback, and psycopg puts the `DETAIL` in its message.

When to revisit: a deadlock or a refused write that Pulse's own log cannot explain; or acksession runs a managed
Postgres, when `make deploy-check` could read these settings and warn.

## Amended 2026-12-27: how much of the log is kept, and what a check writes

"Stdout, where Docker collects it" left the end to Docker, and its usual default driver, `json-file`, has none. Three
lines a check, 1.5 KB on disk, are 440 MB a day for 100 monitors every 30 s: with nothing else growing, a 40 GB disk is
full in three months, and a full disk stops every check. A log is deleted only with its container, at an upgrade.

| Option | Gives | Costs |
| --- | --- | --- |
| Leave it to the host, and say so in docs/DEPLOY.md | the host's own driver is never overruled | a host that skips the line fills its disk |
| `json-file` with `max-size` and `max-file` in `compose.yaml` | agents can read the files | the options are refused by other drivers, and the container with them: a host that ships its logs has to edit `compose.yaml` |
| **`${PULSE_LOG_DRIVER:-local}`, no options** (chosen) | a limit on every host by default, and one line in `.env` for any other driver | the default overrules the host's own driver: a host that ships its logs must name it, once |

- 100 MB a container is Docker's own default for `local` (5 files of 20 MB), which Docker recommends over `json-file`
  to avoid filling disks. Measured with 150 MB of Pulse's lines: the newest 92 MB stayed readable; with 136 MB, 78 MB.
  The least is just after the oldest file is deleted: the days below count 80 MB.
- Options belong to the host: Docker adds those of its `daemon.json` to a container that names the same driver (tried
  with `json-file`), and none otherwise.
- `docker compose logs`, with `--since` and `-f`, reads `local` as before, so every command of the runbooks stands. With
  a driver that sends lines away it reads the copy Docker keeps (tried with `syslog`).
- A driver the host does not offer stops the container from starting (tried: `journald`), so docs/OPERATIONS.md has the
  operator try it first.
- Compose recreates every container once when this arrives or the driver changes, Postgres and Redis too: 7 s for
  those two, their volumes kept, nothing recreated the next time.

Known limits: the size is per container, not a number of days, and cannot be set without the host's `daemon.json`. The
separate `shop` project and the load test's own stacks, for development only, keep the host's default.

When to revisit: an incident whose lines were already gone; or a log store is chosen, whose driver then becomes this
installation's.

### What an anonymous request can write

A log with an end can be emptied by filling it, and `api` writes for anyone. A refused request had
its caller's text written whole, more than once: up to 14.7 KB measured on gunicorn, 81 KB in a test.

`core.logs` now keeps 128 bytes, as JSON writes them, of a text its caller chose, and the text's length: in
`request finished`, in Django's lines about a refused request (without their traceback: it is Django's code) and in
gunicorn's about a malformed one. 128 holds the longest route with the longest slug and ids, and Django's words before
it, so no real request is cut (`tests/core/test_anonymous_lines.py`). The request id was bounded already, at 64.

| | Before | Now |
| --- | --- | --- |
| Most a refused request was seen to write on gunicorn | 14,733 bytes | 732 bytes; under 1 KB with the longest slug (tested) |
| Time for one local client to write 80 MB | 2 s (calculated, at 3,100 requests a second) | 34 s (3,200 a second measured, on a busy laptop) |

So the bound buys a factor of 20, and the log is still no evidence: an hour's lines, at any traffic, are gone in the
same 34 seconds. What must hold is elsewhere, or named as open:

| Option for "what did a leaked key read?" | Gives | Costs |
| --- | --- | --- |
| **Say so, and send logs to a store where it matters** (chosen now) | nothing to build: `PULSE_LOG_DRIVER` does it | an installation without a store cannot answer after a flood |
| A larger limit for `api` | ten times the size, ten times the time: 6 minutes at 1 GB | disk, and the same hole |
| A second log, for authenticated requests only | an anonymous caller cannot write to it | a second stream to collect; the key itself, at its 120 requests a minute, still fills 80 MB in 1.4 days |
| **A table: requests per key, route and hour** (recommended next) | an answer from Postgres; its size is bounded by keys, routes and hours, never by requests | a migration, a write path and a retention rule: a change of its own |
| Fewer lines for refused requests over some rate | the flood itself writes little | a threshold to defend, and the attack is no longer visible line by line |

Known limits: a request that fails with a 500 is not a refused one: it writes its traceback whole, 4 to 5 KB measured,
because that is what finds the error. A caller who can cause one gains nothing over the figures above: Pulse answers it
more slowly, and 80 MB took longer. Caddy writes a line per request only while `api` is down (0.5 KB for a short
request, with the whole URL and headers), in the proxy's own log.

> Since 2026-12-28 no proxy is shipped ([ADR 0053](0053-deployment-artefact.md), D6 as amended): what yours logs is set
> there.

When to revisit: a customer asks what a key read; or `api`'s log is found emptied.

### A healthy check writes nothing

With the limit alone, 100 MB of a worker's log is 5.6 hours at 100 monitors every 30 s, and 1.1 hours at 1,000 every
60 s: an error at night is pushed out by morning, by lines nobody reads. Measured with a real worker, bytes written a
check: Celery's `received` 326, Pulse's outcome 306, Celery's `succeeded` 565. The result itself is a row in `checks`.

| Option | Written a day, 100 monitors every 30 s, 1 % not up | Costs |
| --- | --- | --- |
| All three lines | 345 MB: 5.6 hours kept | above |
| Pulse's line only | 88 MB: under a day kept | still mostly healthy checks |
| Celery's loggers at `WARNING` | 88 MB | every other task loses its lines too, which the runbooks read |
| One healthy check in N | in between | a number to defend, and no reader |
| **A line only when there is something to say** (chosen) | 0.9 MB: 85 days kept | silence is not a sign of life |

The rule, in `monitors/tasks.py`:

- `INFO` when the outcome is not `up`, when the task took longer than the monitor's own `timeout_s`, or when it ended
  after the monitor's next check was due. Otherwise `DEBUG`. The target cannot use more than `timeout_s`, so the rest is
  Pulse's: a lock, a slow database, a queue. The time is Celery's own for the whole task, as in the line it replaces:
  waiting for the organization's row or for Redis counts, before the check and after it.
- `core.logs.RoutineTaskFilter` drops Celery's `received` and `succeeded` for `run_check` only, unless
  `PULSE_LOG_LEVEL` is `DEBUG`. Every other line of Celery's, and every other task, is as before.
- `received` was the one line tying a task's id to its monitor when Celery kills a check or discards it. Pulse now
  writes its own line for those, with the monitor: a check that raised, was killed at its time limit, lost its process
  (tried with `kill -9`: Celery's line names neither task nor monitor), or expired in the queue.

Known limits:

- When the whole container is killed, nothing names the checks it was running. They are missing from `checks`.
- Lines from Celery's main process name no organization, as before: it does not open one.
- A healthy check that Pulse held up for less than `timeout_s`, or that waited in the queue for less than its interval,
  writes nothing: up to 30 s for a monitor with the longest timeout. `/ready/pipeline` watches the queue (ADR 0058).
- A failing check still writes one line each time: with every target down, 100 MB is 20 hours at 100 monitors every
  30 s. That is an outage of Pulse's own network, and the limit above bounds it.

When to revisit: a question about healthy checks that the `checks` table could not answer; or the scheduler's log, now
the largest at rest (9 MB a day, 9 days kept; since [ADR 0069](0069-fairness-between-organizations.md)'s tick every 5 s
18 MB, 4 days, computed), proves too short.
