# 58. Readiness and pipeline health

- Status: accepted; the `scheduler` container and `GET /ready/pipeline` with the
  signals `scheduler`, `checking`, `redis` and `delivering` (over delivery per
  destination, [ADR 0054](0054-delivery-per-destination.md)) built 2026-12-15. The
  choices settled before it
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

Settled before this record: `GET /ready/pipeline`, apart from `/ready`, so a delivery
backlog never takes the API out of a load balancer (ADR 0018 amended). Metrics alone, the
other option, need a scraper, which an installation may not have (written down here on
2026-12-28). What follows is how.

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
| **`PULSE_DEPENDENCY_TIMEOUT_S` per signal**, chosen: each statement gets what is left (`statement_timeout`, local to its transaction); organizations not reached in time are skipped and the signal fails "over budget" | a slow signal cannot fail another; the worst case is known: 2 s each for `scheduler` and `delivering`, 2 s more for `scheduler`'s Redis read, only when monitors wait behind their own organization's checks, 2 s for `checking`'s Redis read and 2 s more for its count of stale monitors once it fails, two Redis pings of 2 s: 14 s in all. Measured with Redis stopped: about 8 s, since a stopped container's name is slow to fail to resolve, as for `/ready` | a large installation could fail a signal by size alone (When to revisit) |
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
monitor is due since more than 60 s (the tick, 10 s then, 5 s now, plus margin), unless its
organization's own checks used every slot it has and ticks still come ([ADR 0069](0069-fairness-between-organizations.md)); `checking` when checks
were queued more than 120 s ago and none has finished since (a check's 75 s hard limit
plus margin); `redis` when the broker's or the cache's Redis does not
answer a PING within `PULSE_DEPENDENCY_TIMEOUT_S`; `delivering` when work is overdue
by 5 minutes with nothing attempted (past the first retries of ADR 0054), or when 5
attempts of one type fail in 15 minutes for a cause no organization produces, with
none of that type sent (webhooks: in 3 organizations).

| Option | Gives | Costs |
|---|---|---|
| **Constants**, chosen (the ticket's decision) | each follows from the tick or a check's time limit: changing one alone makes the signal wrong rather than tuned | an installation cannot make them more or less patient without a release |
| Settings with bounds | what the rule for every ticket asks of a value people may want to change | a setting, a start check and a README line each, for values derived from code |

### What "a delivery overdue" means

The ticket: `delivering` fails "when a delivery has been due for more than 5 minutes",
and one organization's broken destination must not fail it. Read literally, the two
contradict each other: a delivery waits behind an earlier one of its order while that
one retries (up to `PULSE_DELIVERY_RETRY_MINUTES`, 30), and deliveries to one hanging
receiver go one at a time (ADR 0054), so both stay due for longer than 5 minutes while
everything works as designed.

| Option | Gives | Costs |
|---|---|---|
| Any delivery due for more than 5 minutes (the literal rule) | simple | fails on one broken destination's queued followers, and on the queue behind one slow receiver: the ticket's own criterion fails |
| Heads only: due, and waiting for no earlier delivery of its order | followers are not counted | many incidents to one hanging receiver still fail it |
| **Heads, or a lease expired, overdue by 5 minutes, in an organization where no attempt started in those 5 minutes**, chosen | a stopped `deliveries` container (nothing attempted anywhere) fails it in every organization with due work; one organization's broken or slow receiver keeps attempts starting, or waits for a retry time in the future, so it holds | a queue message lost in an organization whose other deliveries keep flowing is not seen (Known limits) |

A lease expired counts only for email and Slack, whose transport is the
installation's (the operator's relay, Slack's host). A webhook receiver is the
organization's, and one that trickles its answer a byte at a time is killed at the hard
limit with its delivery left `sending` past its lease until the sweep takes it over
([ADR 0062](0062-unsent-deliveries.md)), and the next attempt trickles the same way.
Counted, that one receiver would fail every installation's answer. A due webhook
delivery still `pending` does count: no receiver acts on a delivery before it is
claimed, and the receiver's slot frees when its lease expires (`_paced` counts only
live leases), so the next one is claimed. That is how an installation whose
destinations are all webhooks sees a stopped `deliveries` container.

| Option | Gives | Costs |
|---|---|---|
| Every kind, pending heads and expired leases | the simplest rule | one organization's trickling receiver fails every installation's answer, for as long as its lease stays expired |
| Email and Slack only (the first fix) | no receiver of an organization's can move it | a stopped `deliveries` container is not seen while all due work goes to webhooks: never, on an installation with only webhooks |
| **Pending heads of every kind, expired leases for email and Slack only**, chosen | a stopped container is seen whatever the destinations; a trickling receiver is not counted | a webhook stuck `sending` is not seen (Known limits) |

A delivery rate limited by `deliveries_per_hour` or a mail limit is due at its slot, in
the future, so it is not overdue. Ended deliveries (sent, failed, expired, skipped) never are.

### Failing everywhere

The ticket judges delivery failure installation-wide, so one client's broken receiver
never fails Pulse's signal; the coordinator's ruling (no value an organization can
write moves a signal) narrows what counts as failing. An organization chooses its
receivers, its Slack token and its email addresses, so a refusal from any of them is
its own: it never counts. What counts, over the attempts started in the last 15
minutes, per type of destination, summed over organizations, from what
`notifications.strategies` records:

| Type | Counts | Never counts |
|---|---|---|
| email | before the relay has the recipient: the relay unreachable, timing out or unreadable (`relay_unavailable`, `unreadable_reply`), or refusing at the greeting, HELO, AUTH or MAIL FROM (`relay_refused`, any code): only Pulse's connection, login and sender are involved | anything from RCPT on, whatever the code: a refusal (`recipient_refused`, or a permanent 5xx) or no answer (`recipient_unanswered`), since a relay may refuse or verify a recipient by its domain, which the organization chose; Pulse's own mail limits (`rate_limited`); mail switched off (`mail_off`, the operator's choice) |
| Slack | no answer from the network (`name_not_resolved`, `timeout`, `connection_refused`, `connection_error`): every Slack URL starts with `PULSE_SLACK_WEBHOOK_BASE`, so that is Slack's host | any HTTP answer from Slack: a revoked token (404), a refusal (403), Slack's own errors (5xx) |
| webhook | no answer from the network, only when it happens in at least 3 organizations | any HTTP answer; network failures in fewer than 3 organizations |

It fails when at least 5 attempts of a type count and none of that type was sent by
any organization. `blocked` (one destination's address refused by the allow list),
`lease_lost` (a dead process, which overdue work shows only when no other takes its place:
[ADR 0054](0054-delivery-per-destination.md), _A worker's death ends no alert_), a fault
in Pulse that ends the delivery at once (`cannot_decrypt`, `send_failed`), a database error
recorded as `send_failed` too (tried again since 2026-12-28:
[ADR 0054](0054-delivery-per-destination.md); one while a mail's place is reserved is
`relay_unavailable` and counts, below) and unfinished attempts never count.
The codes that count are `NOT_REACHED` and `RELAY_DOWN` in `notifications.strategies`,
beside the senders; a test fails when a sender records a code nobody placed.

| Option | Gives | Costs |
|---|---|---|
| 5 failed attempts (`rejected` or `error`) to 3 destinations, none sent (the first build) | sees a relay, Slack or network outage, and receivers broken everywhere | one organization's 3 receivers answering 500 fail every installation's answer whenever nothing else of that type was sent |
| Failing destinations in 3 organizations, any cause | one organization cannot trip it | three organizations' broken receivers still read as Pulse's failure; a relay or Slack outage in an installation of fewer organizations is never seen |
| **Only causes no organization produces**, chosen (the coordinator's ruling) | a relay or Slack outage fails it from one destination; a receiver's answer never does | a single-organization installation never trips the webhook rule; a revoked Slack token is seen per delivery only; a failure that spares some receivers is not seen (Known limits) |

For email the step decides, not the reply code: RFC 5321 lets a relay answer 421 to any
command, and a common relay answers `454 4.7.1 Relay access denied` at RCPT for a
domain it will not relay to. `core.mail` marks a failure once the relay has the
recipient (`MailRefused.at_recipient`, `MailUnavailable.at_recipient`), and the
strategy records it apart. `relay_unavailable` also covers the mail limits' lock being
busy, and a reservation the database did not finish: passing causes inside Pulse, which
count with the relay.

Both parts are one statement per organization (the ticket: one query per
organization), under the same budget. They read `ix_delivery_due`,
`ix_delivery_destination_order` and `ix_attempt_started_at`: about 1 ms on 10,000
deliveries and their attempts (`EXPLAIN ANALYZE`, 2026-12-15, with the rule above).

### No organization can move a signal

`/ready/pipeline` is the installation's: no value an organization can write may change
its answer. A signal reads only what Pulse's own processes write:

| Signal | Reads | Written by |
|---|---|---|
| `scheduler` | each monitor's `next_check_at`, `check_held_until` and `deleted_at`; when the last tick ended (a Redis key) | the tick, the checks, and the services, which never put `next_check_at` in the past (below) |
| `checking` | two Redis keys | the tick and the worker (below) |
| `redis` | a PING to each Redis | nobody |
| `delivering` | each organization's due deliveries (leases expired: email and Slack only), and the last 15 minutes of attempts, of which only the causes no organization produces (above) | `notifications.deliveries` and its strategies, from the SMTP step `core.mail` reports |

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
Slow targets are different: those of a few organizations can fill every worker process
(2 each while others are active, [ADR 0069](0069-fairness-between-organizations.md)), but each of their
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
hosts' clocks are compared. A third, `pipeline:checks:ticked`, set when a tick ends, is
`scheduler`'s ([ADR 0069](0069-fairness-between-organizations.md)). A task's end is Celery's `task_postrun` (a result or an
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

### The self-watch

The ticket makes Pulse watching itself a setup, not code: a monitor in acksession's
organization on `http://api:8000/ready/pipeline`, that organization with a destination
on another channel than the one most likely to fail (README, _Pulse watches itself_).
Tried once (2026-12-15): with the mail relay stopped, `delivering` failed 23 s after
alert emails were queued, the self-watch opened its incident 2 min 49 s after the stop,
and Slack received the alert 2 s later while its email failed. It cannot report what
it needs itself (the tick, the worker, `deliveries`), and in production it needs `api`
in the installation-wide `PULSE_ALLOWED_PRIVATE_HOSTS` until grants per organization
exist (ADR 0015).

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
  uses the index on `next_check_at`; `delivering` one statement over its deliveries
  and the last 15 minutes of attempts), and `checking` one Redis script, counting the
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
- Pulse cannot report its own complete outage, and its self-watch cannot report a
  stopped `scheduler`, `worker` or `deliveries`, which it needs to be checked and to
  alert: something outside Pulse has to poll (README, _What Pulse can and cannot
  detect about itself_).
- An installation of fewer than 3 organizations never trips `delivering`'s webhook
  rule: a network failure that stops every webhook is seen only as each delivery
  fails at the end of its retry window (ADR 0054).
- The webhook rule takes 3 organizations to be 3 actors. One person with 3
  organizations can fail it on a quiet installation: anyone where `PULSE_SIGNUP=open`
  (ADR 0049; closed by default), or a customer given 3 organizations, each with a
  webhook to a host that refuses connections.
- "None sent" is counted across organizations: `delivering` sees a transport failing
  for everyone, not one failing for some. A resolver outage that stops every webhook
  named by host is hidden while one organization's webhook to an IP address still
  sends.
- A revoked or refused Slack token, and a relay refusing a recipient (or not
  answering once it has one), are seen per delivery only, never by `delivering`.
- A webhook delivery stuck `sending` past its lease (its process killed, for example
  by a receiver that trickles bytes) is not seen by `delivering`; the sweep takes it
  over within a minute of its lease running out
  ([ADR 0062](0062-unsent-deliveries.md)), and the organization sees it in its
  delivery log.
- A queue message lost in an organization whose other deliveries keep starting
  attempts is not seen by `delivering`; the sweep queues its delivery again about
  2 minutes after it was due ([ADR 0062](0062-unsent-deliveries.md)).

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
- `PULSE_SIGNUP=open` is turned on, or one customer holds 3 organizations: then the
  webhook rule counts organizations with an age or an owner apart, or webhooks leave
  `delivering`.
- An installation of one or two organizations relies on webhooks, or a webhook outage
  is found only from failed deliveries: then a check of the network from Pulse's own
  side (ticket 43's `network` signal) rather than a lower `FAILING_ORGANIZATIONS`.
- A revoked Slack token goes unnoticed for a day (a team's alerts end failed and no
  one asks): then a per-destination health view for each organization, not a
  pipeline signal.
- The number of organizations makes an uncached computation exceed its budget (`over
  budget after` in the log): one statement over every schema, or verdicts computed by
  a task with their age checked by the reader.
