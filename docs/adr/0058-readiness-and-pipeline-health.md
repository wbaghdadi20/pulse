# 58. Readiness and pipeline health

- Status: accepted; the `scheduler` container built 2026-12-15. The ticket's choices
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

## Decision

`CELERY_TASK_ROUTES` sends `monitors.tasks.enqueue_due_checks` to the queue
`scheduler`. Compose runs `scheduler`, the `worker`'s image and environment, with
`celery -A config --quiet worker -Q scheduler --concurrency 1`, the same restart
policy and health check as `worker` (`inspect ping` to its own node), 80 s to stop, on
the `default` network only. A release host gives it `PULSE_SCHEDULER_MEMORY` (256m by
default). `worker` keeps consuming the default queue only.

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

## When to revisit

- One tick in the largest installation takes more than half its 60 s limit (the
  `queued N checks` lines in `scheduler`'s log against their times): the claim needs
  splitting before a second tick container would help, since two would claim the same
  organizations in turn.
- `scheduler`'s memory under a tick passes 200m of its 256m default.
