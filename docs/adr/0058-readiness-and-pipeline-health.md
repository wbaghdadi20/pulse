# 58. Readiness and pipeline health

- Status: accepted; the `scheduler` container and `GET /ready/pipeline` with the
  signals `scheduler`, `checking` and `redis` built 2026-12-15; `delivering` follows
  delivery per destination ([ADR 0054](0054-delivery-per-destination.md)). The ticket's choices
  (pipeline health on its own endpoint, apart from `/ready`; the status code public and
  the details behind the metrics token; the tick in its own container; fixed
  thresholds as constants; delivery failure judged installation-wide; no outbound
  heartbeat; the self-watch as a documented setup) were accepted by the owner with the
  phase 2 plan on 2026-12-10. The engineering choices below are this ADR's.
- Builds on: [ADR 0005](0005-scheduling.md) (the tick),
  [ADR 0018](0018-health-and-readiness.md) (`/health` and `/ready`),
  [ADR 0021](0021-early-ack-and-grace-period.md) (grace periods),
  [ADR 0041](0041-releases-that-stay-compatible.md) (compatible releases),
  [ADR 0042](0042-production-defaults-on-one-compose-host.md) and
  [ADR 0053](0053-deployment-artefact.md) (one Compose host, memory limits),
  [ADR 0047](0047-truthful-status.md) (the freshness limit).

## Context

`/ready` says only that a process can serve: Postgres and Redis answer. With `beat` or
`worker` stopped it stays 200 while no monitor is checked, and it has to, because it
decides whether the API gets traffic (ADR 0018). acksession has no other monitoring
system, so Pulse must say on its own whether it is doing its work, in a form any
poller can read.

Two failures look alike today: nothing claims due monitors, or monitors are claimed
and no result arrives. Both stop together, because the 10 s tick
(`enqueue_due_checks`) runs in `worker` beside the checks it queues. A signal can only
tell them apart if the tick and the checks run in different processes.

## Options

### Where the tick runs

| Option | Gives | Costs |
|---|---|---|
| **A queue `scheduler` and a container of its own that consumes only it**, chosen | a stopped `scheduler` and a stopped `worker` fail different signals; a burst of slow checks never delays the tick | one more container, its memory and its database connection |
| The tick on its own queue, consumed by `worker` too (`-Q celery,scheduler`) | no new container | the tick still stops with `worker`: nothing is told apart |
| The tick stays in `worker` | nothing to run | the signals cannot tell the two failures apart |

### What moves

Only `enqueue_due_checks`. The hourly roll-up and the daily deletions stay on the
default queue: the ticket names the tick, and the signals need only the tick apart.
`run_check`, which the tick queues, is routed to the default queue as before: a
message's queue follows its task's route, never the queue of the task that sent it.

### The container's networks

| Option | Gives | Costs |
|---|---|---|
| **`default` only**, chosen | the tick claims monitors and queues messages; it never calls a target, so it never reaches `pulse-targets` or `monitoring` | none: if the tick ever needs a target, the network is one line |
| The same networks as `worker` | identical services | reach it never uses |

### Concurrency and the grace period

`--concurrency 1`: one tick at a time; a tick that outlasts 10 s makes the next one
wait, and it expires unstarted after 10 s (ADR 0005), so ticks never pile up. Two
ticks that do overlap are safe as before: claims are `FOR UPDATE SKIP LOCKED`. The
grace period is 80 s, above the tick's 60 s hard limit, so a stop lets a running tick
finish (ADR 0021).

### Where pipeline health is answered

The ticket decides it: `GET /ready/pipeline`, apart from `/ready`, so a delivery
backlog never takes the API out of a load balancer (ADR 0018 amended). What follows is
how.

### Where the signals live

| Option | Gives | Costs |
|---|---|---|
| **`core/pipeline.py`: one function per signal, a registry `SIGNALS` (name to function)**, chosen | the view, the cache and the transition log iterate the registry, so a signal (a queue, backups, the network) is its function and one line; tests replace one entry, as they do `readiness.CHECKS` | the functions that read monitors import from `monitors` inside the function, as `orgs.tenancy` does |
| A class per signal with a base class | structure | nothing shared needs it |
| Each app registers its own signal at import | the code sits beside its tables | the endpoint's meaning spread over apps, and import order decides what is registered |

### When the signals are computed

| Option | Gives | Costs |
|---|---|---|
| **In the API process, on request, kept 10 s in that process**, chosen | the answer does not depend on the pipeline it judges; the API is the one part `/ready/pipeline` can never report on anyway | each gunicorn process (2 by default) computes its own: at most `WEB_CONCURRENCY` computations per 10 s, whoever calls |
| A beat task writes verdicts to Redis or a table | one computation per 10 s | the task runs on the pipeline it measures: a stopped worker freezes the last `ok` unless every reader checks its age, and Redis down hides everything |

The kept verdicts serve calls with and without the token alike. That bound is the
endpoint's protection against floods: like `/ready` it is public and never rate
limited, since a 429 would read as "down". Gunicorn runs sync workers with one thread,
so the cache needs no lock.

### The time budget

| Option | Gives | Costs |
|---|---|---|
| **`PULSE_DEPENDENCY_TIMEOUT_S` per signal**, chosen: each statement gets what is left (`statement_timeout`, local to its transaction); organizations not reached in time are skipped and the signal fails "over budget" | a slow signal cannot fail another; the worst case is known: 2 s for `scheduler`, 2 s for `checking`'s Redis read and 2 s more for its count of stale monitors once it fails, two Redis pings of 2 s: 10 s in all. Measured with Redis stopped: about 8 s, since a stopped container's name is slow to fail to resolve, as for `/ready` | a large installation could fail a signal by size alone (When to revisit) |
| One budget for every signal | a shorter worst case | one slow signal fails the others and hides which part broke |
| A statement timeout only (the ticket's words) | simple | with N organizations the loop takes up to N times the timeout |

A timeout, an organization whose schema fails, or any exception is `failed`, logged
with its cause, never a 500. A statement Postgres cancels for the budget ends the
visit there (`pipeline: the budget ran out in <organization>`, with the statement's
error) and the signal fails "over budget", not that organization. Comparisons are on
the database clock, read once as the signal starts; the whole computation, the list
of organizations included, runs under the budget as a statement timeout.

Each organization is read in a transaction of its own, so the locks a visit takes
(`ACCESS SHARE` on its tables and indexes) end with it. One transaction around every
visit would hold them all until the signal ends: lock-table slots shared with a dump,
and a migration's `ACCESS EXCLUSIVE` in every visited schema waiting up to the budget.
A test counts this process's locks in the other schemas during each visit: none.

### The thresholds

The ticket fixes them as constants, and the README lists them: `scheduler` fails when a
monitor is due since more than 60 s (the 10 s tick plus margin); `checking` when checks
were queued more than 120 s ago and none has finished since (a check's 75 s hard limit
plus margin); `redis` when the broker's or the cache's Redis does not
answer a PING within `PULSE_DEPENDENCY_TIMEOUT_S`.

| Option | Gives | Costs |
|---|---|---|
| **Constants**, chosen (the ticket's decision) | each follows from the tick or a check's time limit: changing one alone makes the signal wrong rather than tuned | an installation cannot make them more or less patient without a release |
| Settings with bounds | what the rule for every ticket asks of a value people may want to change | a setting, a start check and a README line each, for values derived from code |

### No organization can move a signal

`/ready/pipeline` is the installation's: no value an organization can write may change
its answer. A signal reads only what Pulse's own processes write:

| Signal | Reads | Written by |
|---|---|---|
| `scheduler` | each monitor's `next_check_at` and `deleted_at` | the tick, and the services, which never put `next_check_at` in the past (below) |
| `checking` | two Redis keys | the tick and the worker (below) |
| `redis` | a PING to each Redis | nobody |

`next_check_at` is read-only in the API; the one write by a member that moved it
backwards was a shorter interval, which made a monitor due one new interval after its
last result: for a monitor checked 55 minutes ago and cut to a 60 s interval, 54
minutes ago, enough for `scheduler` to fail until the next tick, and repeatable by any
team member or team key. Now it is due then or now, whichever is later, unless it was
already due: then it keeps its time, so a real lateness stays visible. What users see
changes in one place: such a monitor's `next_check_at` reads the time of the change
instead of a time in the past. It is checked at the next tick as before. Creating and
restoring a monitor make it due now; deleting it, never; claiming moves it forward.

An organization can still load the pipeline. Enough monitors make a tick long, so
monitors stay due for more than 60 s and `scheduler` fails, as for any other cause.
Slow targets are different: they can fill every worker process, but each of their
checks still ends (killed at 75 s), so `checking` stays `ok` while other
organizations' checks wait or expire unrun (Known limits; SECURITY.md, accepted
risks).

### How `checking` judges the worker

| Option | Gives | Costs |
|---|---|---|
| More than half the monitors past their freshness limit (the first build) | reads what users see on the status page | a monitor's freshness is its organization's to move: targets that answer too slowly are killed at 75 s with no result, and a shorter interval shrinks the limit at once; an organization holding most monitors keeps every installation's answer at 503 |
| The same, organizations weighed instead of monitors | one organization counts once | still an organization's data: a few small organizations, or the only one, still move it |
| **The worker's record of the check tasks it ends**, chosen | nothing an organization writes reaches it; a check killed at its time limit counts as ended, so slow targets cannot fail it; a stopped worker fails it 120 s after the first unanswered tick | a worker that ends its checks without recording results is not seen by `checking` (Known limits) |

Two keys in the cache's Redis (`PULSE_REDIS_URL`), the installation's, so without a
schema, each kept a day: `pipeline:checks:waiting`, set by the tick when it queued
checks and none has ended since (the first time kept, a later tick only keeps it
alive), and `pipeline:checks:finished`, set when a `run_check` ends, which deletes the
first. Both hold Redis's own clock, read in the script that writes them, so no two
hosts' clocks are compared. A task's end is Celery's `task_postrun` (a result or an
exception) or `task_failure`, which Celery 5.7 also sends from the worker's main
process when it kills a task at its hard limit (`celery/worker/request.py`,
`on_timeout`); tests run that path. `checking` fails when the first key is older than
120 s. How many monitors are past their freshness limit is told in the logged reason
only, counted as before: not deleted, not in maintenance, older than their limit since
created or restored (ADR 0048), and claimed on time.

### Who sees which signal failed

The ticket decides the status code is public and the details need the metrics token,
`PULSE_METRICS_TOKEN`, shared with the metrics endpoint that comes later. How:

- Blank (the default), nobody sees details. Set, it must be at least 32 characters
  (`pulse.E041`).
- `Authorization: Bearer <token>` exactly, compared in constant time on bytes. A
  missing, malformed or wrong token gets the same status, body and headers as none,
  never a 401: a poller must never read "unauthorized" as "down", and an attacker
  learns nothing about the token.
- Every answer carries `Cache-Control: no-store`, so no proxy keeps a detailed answer
  and hands it to someone without the token.
- Without the token the body is `{"status": "ok"}` or `{"status": "degraded"}` and
  nothing else: no signal, host, organization, count, reason or time. With it, also
  `signals`, each `ok` or `failed`. Reasons go to the log only.

| Option | Gives | Costs |
|---|---|---|
| **The metrics token**, chosen (the ticket's decision) | one secret for the people who operate Pulse | whoever may read metrics may read signals too |
| A token of its own | separate audiences | one more secret for the same audience |

### Logging changes

Each API process keeps the last verdict of each signal and logs a change at WARNING:
`pipeline signal checking is now failed: checks queued 130 s ago and none finished
since (the last 135 s ago); 3 of 4 counted monitors past their freshness limit`, then `pipeline signal checking is now ok`. A process's first verdict is logged
only when it fails. Reasons may name organizations by slug and counts, never a host or
a secret: a Redis or database error is logged beside it, with its traceback, as
`/ready` does.

### No outbound heartbeat

Pulse sends nothing anywhere to say it is alive (the owner's decision of 2026-12-10: no
mandatory heartbeat vendor). `/ready/pipeline` is polled instead, by whatever
acksession chooses; a complete outage of Pulse is a documented limit.

## Decision

`CELERY_TASK_ROUTES` sends `monitors.tasks.enqueue_due_checks` to the queue
`scheduler`. Compose runs `scheduler`, the `worker`'s image and environment, with
`celery -A config --quiet worker -Q scheduler --concurrency 1`, the same restart
policy and health check as `worker` (`inspect ping` to its own node), 80 s to stop, on
the `default` network only. A release host gives it `PULSE_SCHEDULER_MEMORY` (256m by
default). `worker` keeps consuming the default queue only.

`GET /ready/pipeline` answers 200 `{"status": "ok"}` when every signal in
`core.pipeline.SIGNALS` holds, 503 `{"status": "degraded"}` otherwise, with `signals`
for the holder of `PULSE_METRICS_TOKEN`, `Cache-Control: no-store` always. The signals
are computed in the API process at most every 10 s, each within
`PULSE_DEPENDENCY_TIMEOUT_S`, over every active organization through
`orgs.tenancy.in_each_organization`; a failure to compute one is `failed`. Changes are
logged at WARNING. `/ready` is unchanged.

## Consequences

- Stopping `scheduler` stops the ticks and nothing else: the queued checks still run.
  Stopping `worker` stops the checks, alerts and roll-ups; the ticks still claim and
  queue, and the checks they queue expire after their interval, as before.
- One more container to run, with one more database connection while a tick runs
  (README, _Database connections_).
- Every list of Pulse's services names it: the Makefile's restore guard,
  `make deployed`, `make restore-clear-redis`, `make demo-ready`, `make loadtest-up`,
  docs/DEPLOY.md and CI's `compose` job.
- Upgrading: the new beat routes the tick to `scheduler` from its first send. `make up`
  starts every service together, so at most a few ticks expire before `scheduler`
  takes them. Rolling back to v0.2.0, from before `scheduler`, keeps the newer
  checkout (docs/DEPLOY.md, _Rolling back_), so its `compose.yaml` still starts
  `scheduler`, with the old image: that release's beat queues the tick on the default
  queue, `worker` runs it, and `scheduler` waits idle on a queue nobody sends to.

- `/ready/pipeline` reads one indexed query per organization and signal (`scheduler`
  uses the index on `next_check_at`), and `checking` one Redis script, counting the
  monitors past their freshness limit only once it fails; at most every 10 s per API
  process.
- Each check task ends with one Redis write, and each tick that queued checks with one.
- A signal is a function and one line of `SIGNALS`; the schema lists the registry's
  names, so a new one changes `docs/openapi.yaml` additively (ADR 0041).

## Known limits

- Each API process keeps and logs its own verdicts, and only when someone asks: with
  nobody polling, nothing is logged; two processes may answer from verdicts up to 10 s
  apart.
- `checking` sees check tasks end, not results recorded: a worker whose writes to
  Postgres fail stays `ok` there (`/ready` fails if Postgres is down). Nor does it see
  a worker too slow for its queue: messages not picked up within their interval
  expire unrun while the ones it takes end. Both show as stale monitors on the status
  pages and in the reason once `checking` fails.
- Pulse cannot report its own complete outage, nor its API being down: something
  outside it has to poll (README, _Health and readiness_).

## When to revisit

- One tick in the largest installation takes more than half its 60 s limit (the
  `queued N checks` lines in `scheduler`'s log against their times): the claim needs
  splitting before a second tick container would help, since two would claim the same
  organizations in turn.
- `scheduler`'s memory under a tick passes 200m of its 256m default.
- Monitors go stale on status pages while `checking` stays `ok`, or `run_check`
  messages expire unrun (the worker's log): then a signal for the queue's backlog,
  read from the broker, not from monitors.
- acksession picks an outside monitor that needs a push from Pulse rather than polling
  `/ready/pipeline`: an outbound heartbeat, its target the operator's setting.
- A signal flaps: more than a few `is now failed` lines a month that no stopped part
  explains. Then the thresholds become settings with bounds.
- The number of organizations makes an uncached computation exceed its budget (`over
  budget after` in the log): one statement over every schema, or verdicts computed by
  a task with their age checked by the reader.
