# 66. Metrics about Pulse, and the backups' status file

- Status: accepted, built 2026-12-26
- Builds on: [ADR 0058](0058-readiness-and-pipeline-health.md) (the signals, the
  metrics token, one visit per organization within a budget),
  [ADR 0052](0052-offsite-backups.md) (what the off-site copy records),
  [ADR 0029](0029-backups.md) (the dumps), [ADR 0062](0062-unsent-deliveries.md)
  (unsent deliveries), [ADR 0047](0047-truthful-status.md) (a monitor's state).

## Context

Pulse had no numbers about itself. `/ready/pipeline` says whether checks are queued
and run and alerts leave, not how late, how many or since when, so a growing delay or a
pile of failed alerts was learnt from customers. A failing backup made the `backup`
container unhealthy, which nothing outside Docker sees, and a stopped one said nothing.

## Options

### What is counted

| Option | Gives | Costs |
| --- | --- | --- |
| A series per organization | the organization behind a number at a glance | thousands of organizations are thousands of series in the operator's tool; customers' names leave Pulse with every scrape |
| **Totals over every organization**, chosen | about 40 series, and one per reason or kind of mail seen, whatever the installation's size; nothing about a customer | the number says something is wrong, not for whom: the API's log and the organization's own pages say that |

### Who computes it

| Option | Gives | Costs |
| --- | --- | --- |
| Counters kept by each process, with a client library | cheap reads; rates and histograms | a counter in a stopped worker is what cannot be read when it matters; `api`, `worker` and `deliveries` each need an endpoint or a shared directory |
| A periodic task writes the numbers | one computation, whoever asks | a stopped worker or `beat` stops the numbers that must show it |
| **On request, in `api`, from Postgres and Redis**, chosen | true while everything but `api` and Postgres is stopped; nothing to keep | each scrape is a computation, bounded below |

The text format is written by hand: every value is a number read once, so a library
would only format the lines.

### Asking every organization

Measured on 2026-12-26 on a development computer, with 99 organizations of 5 monitors
and 1,440 checks each, sizes and the pipeline's signals left out. The computer was busy
with other work (load average 17 to 23 on 16 processors), so the lowest of several runs
says more than the middle one.

| Option | Lowest | Gives | Costs |
| --- | --- | --- | --- |
| Six queries per organization through the ORM | 1,592 ms | the simplest code | more than half was Django writing the same SQL 99 times |
| **One statement per organization, its SQL written once per computation from the ORM's queries**, chosen | 316 ms | the same queries, one round trip | the answers come back as JSON rows, read by name |
| One statement over every schema | not measured | one round trip in all | it locks every organization's tables at once, and one slow or missing schema loses all |

### How the last backup is known

| Option | Gives | Costs |
| --- | --- | --- |
| **`backup.py` writes `status.json` in a volume of its own, mounted read-only in `api`**, chosen | `api` learns three times and a file name, and never sees a dump | one more volume, which another platform mounts the same way |
| `api` mounts the dumps' volume read-only | no new file | the process that faces the internet could read every organization's dump, against ADR 0029 |
| `backup.py` writes a row in Postgres | no volume | the backup depends on Pulse's schema, its row is inside the dump it describes, and a failed dump because Postgres is down cannot be written |

The volume goes one way: `api` can wait for nothing there, and nothing there can make
`backup` wait. A read-only mount refuses writes but not locks, so `backup` takes its lock
on a file beside the dumps, which `api` does not mount, and gives up on it after 10
seconds: its holder writes a few hundred bytes. (Assumed: that a disk takes less than that for
them. Past it, the status is one dump late, and the log says so.)

### How long a page may take, and how many at once

A process of `api` serves one request at a time, and there are 2 by default. Each read
had a limit, `PULSE_DEPENDENCY_TIMEOUT_S`, and the page none: with that setting at 10 and
the tables locked, scrapes every 30 seconds held both processes, and `/health` took 9.8 s.

| Option | Gives | Costs |
| --- | --- | --- |
| A lower limit for each read | no new code | the sum still grows with each new part and with the setting |
| **One limit for the page, 10 s, and one computation at a time in the container**, chosen | the same bound at every value of the setting; scrapes hold one process at most | with slow tables the parts read last are absent; a second scraper that meets the first gets 429 |
| A process of its own for `/metrics` | scrapes never touch `api`'s processes | a container, its memory and its port, for about a second of work in 30 |

10 s follows from the 25 s a scraper waits: the last read may start just before the limit
and take `PULSE_DEPENDENCY_TIMEOUT_S` to connect (10 at most) after a name that fails
(about 4 s, measured), 24 s in all. It is ten times what a page takes with 100
organizations. The signals that ask nothing of Postgres come first, so with its tables
locked Redis is still told, and so are the backups. A signal cut short by the page is absent, not failed, and `/ready/pipeline`
judges it anew with its own time.

The computations take turns by a lock on a file in the container, not in Redis or Postgres:
the page must answer without either. The kernel frees it when a process dies.

### How the backups answer

Someone without a metrics system must learn of a failed backup too, from an address.

| Option | Gives | Costs |
| --- | --- | --- |
| A signal `backups` in `/ready/pipeline`; an off-site copy that is off fails it | one address; nobody forgets the copy | one status for two facts: on a host without a copy it is 503 every day, and a worker that then stops changes nothing a poller or a self-watch can see (built first, then replaced) |
| The same, but a copy that is off does not fail it | no 503 for months | silent: a host runs with its only copies on the disk they protect. A failing dump, which can also last for days, still hides a stopped worker |
| Metrics and rules only | no address | whoever has no metrics system is told nothing |
| **`GET /ready/backups`, apart**, chosen | each fact has its own answer and urgency; `/ready/pipeline` stays what ADR 0058 says; neither waits for the other | one more address to poll |

### What an off-site copy that is off answers

The backup service cannot tell "not yet" from "never": both are an empty address. ADR 0052
leaves it to this answer to tell it outside development.

| Option | Gives | Costs |
| --- | --- | --- |
| 503, always | nobody forgets it | an installation that decided against one has an alarm that never ends, and it hides a failing dump |
| 200, and the answer's text says `off` | no alarm | a poller that reads the status alone is told all is well |
| **503 until the operator decides: `PULSE_OFFSITE_BACKUP_REQUIRED=false` makes it 200, still told as `off`**, chosen | a copy nobody thought of is an alarm; one decided against is none, and a failing dump shows again | one setting; until someone decides, the 503 for the copy hides a failing dump from a poller without the token |

The setting is read by `api` and not by `backup`, so it is in `.env`, and it excuses no copy
that is set up. So `backup` publishes what `.env.backup` asks for, `setup`, and never only
"no copy": settings it refuses read as `refused`, or a mistake made while repairing a copy
would end the alarm.

### Who decides what a state means

| Option | Gives | Costs |
| --- | --- | --- |
| Times in `/metrics`, and each rule works out the state | no new metric | the answer, the metrics and the rules each decide, and disagree: a refused copy was 200 in one and silent in the others; a rule carries the interval as a number to edit |
| **`judge` in `core/backup_status.py`, published as `pulse_backup_state`; the rules only name states**, chosen | one decision, one table ([docs/HEALTH.md](../HEALTH.md#the-backups-readybackups)), one test over the real `backup.py`, the answer, the metrics and the rules | up to 15 more series |

Of two states that hold, the more urgent is told, so `failing` never hides `late`. A time
after now is `future` and never `ok`: `backup` and `api` run on one host and read one clock,
so no tolerance is needed.

### Who sees which copy failed

| Option | Gives | Costs |
| --- | --- | --- |
| The token's holder only, others get 401 | nothing about backups in public | a monitor in Pulse sends no token, and it is the one watcher every installation has |
| **`ok` or `degraded` to anyone, each copy's state to the token's holder**, chosen, as `/ready/pipeline` | any poller works | anyone can learn that this installation has no good backup now, though not which, nor since when. A proxy that refuses `/ready/backups` from outside closes it, and a monitor inside still reads it |
| Everything to anyone | no token | an attacker learns that there is no off-site copy, so that erasing one host is enough |

## Decision

`GET /metrics` answers Prometheus text format 0.0.4 to the holder of
`PULSE_METRICS_TOKEN`: 401 without it, 404 when none is set, 429 while another process
computes it, never cached by a proxy. Like the health probes it answers over plain HTTP
([ADR 0042](0042-production-defaults-on-one-compose-host.md)). What each metric says,
its rule and what the rule's number rests on are in
[docs/HEALTH.md](../HEALTH.md#the-metrics).

- **A part that cannot be read is absent and logged.** Never a 500, never a 0 that
  means "unknown", never a total that leaves organizations out.
- **Bounds.** An answer is kept 15 s in each process and the sizes 15 minutes. All
  organizations together have `PULSE_DEPENDENCY_TIMEOUT_S`, and so has each other read;
  the page has 10 s for all of them.
  15 s is half of the scrape interval docs/HEALTH.md proposes. Sizes ask the disk about
  each file of every schema (about 60 ms with 99 organizations) and move slowly.
- **A late result counts from when it was due**, for monitors old enough to have one and
  not in maintenance, whether or not they were queued. The signal `checking` leaves out
  the ones not queued, to blame the right part; here a stopped `beat` must show in both
  lags.
- **An unsent alert counts from when it was due**, not from its creation: one sent again
  by hand is not days late, and one behind an earlier alert is not due.
- **Deliveries are counted 24 hours past the age at which they expire.** The first plan
  was the last 48 hours, but at the default limit an alert expires 48 hours after its
  event, so none would ever have been counted.

`backup.py` replaces `/backup-status/status.json` in one step after each dump and each
off-site copy, and at its start:

```json
{"last_good_at": 1798284335, "last_good": "pulse-20261226T112534Z.dump", "failing_since": null,
 "offsite": {"setup": "on", "last_good_at": 1798284334, "last_good": "pulse-20261226T112534Z.dump", "failing_since": null}}
```

`setup` is `on`, `off`, `refused`, `fetch_only`, or `unknown` in a file written anew before
the service has said it again, which it does at each slot. A failure to write the file is
logged and fails no dump.

`GET /ready/backups` reads the file at each request, and asks neither Postgres nor Redis.
What each state answers, which rule it fires and who should ask are in
[docs/HEALTH.md](../HEALTH.md#the-backups-readybackups), once. Each change is a WARNING in
the log, with its times. A copy is late when the last good one is over
`PULSE_BACKUP_INTERVAL_HOURS` plus 2 hours old.
For an off-site copy that is the limit of the container's own health check (ADR 0052). For
the dumps that check waits two intervals (ADR 0029): with daily dumps the answer fails at
26 hours and the container at 48, so a schedule that stopped is known a day sooner here.
Assumed: that a dump takes under 2 hours; the log's `duration_s` says what it takes.

The example rules, `deploy/prometheus/pulse-alerts.example.yml`, are a file to copy.
Pulse depends on no monitoring tool.

## Consequences

- One scrape is one visit to each organization more than `/ready/pipeline`, and grows
  with their number. The whole page, its signals included (lowest of 7 runs, same
  computer, load average 19):

  | Organizations | The totals | The whole page |
  | --- | --- | --- |
  | 0 | 1 ms | 56 ms |
  | 10 | 31 ms | 141 ms |
  | 25 | 78 ms | 270 ms |
  | 50 | 166 ms | 613 ms |
  | 98 | 394 ms | 1,109 ms |

  Measured again on 2026-12-26 at load average 9: 100 organizations of 5 monitors took
  0.77 to 0.97 s in 24 runs, medians 0.82 and 0.83 s. No checks or deliveries were stored
  and the Redis PINGs were left out.

  And on 2026-12-27, the Redis PINGs included and a day of checks stored (1,440 for each
  monitor), at load average 11: 100 organizations of 5 monitors, 15 requests each, nothing
  kept from the one before:

  | One request | Lowest | Median | Highest | Statements |
  | --- | --- | --- | --- | --- |
  | `/metrics`, its sizes asked too (every 15 minutes) | 959 ms | 1,014 ms | 1,086 ms | 1,528 |
  | `/metrics`, as most scrapes are | 885 ms | 972 ms | 1,063 ms | |
  | `/ready/pipeline` | 559 ms | 595 ms | 658 ms | 1,013 |
  | `/ready/backups` | 0.2 ms | 0.3 ms | 0.7 ms | 0 |
  | `/metrics` or `/ready/pipeline` from what the process keeps | | 0.2 ms | | 0 |

  So a scrape of 100 organizations takes about the 1 second that was the goal, not clearly
  less. At about 0.6 ms a statement and three visits to each organization (`scheduler`,
  `delivering`, the totals), one visit for all three is what to try first.

  One of them held 1,000 monitors and 100,000 deliveries, and cost 62 ms by itself.
  Without it, the page with 99 organizations took 902 ms.
- One organization with very many monitors can use up everyone's 2 s. Measured with 90
  checks per monitor in the last 15 minutes, on a busy computer: 1,000 monitors took 0.13
  to 0.24 s, 10,000 took 1.2 to 1.3 s, 20,000 took 1.9 to 2.0 s. Pulse has no limit on
  monitors per organization yet.
- At about 4 ms an organization, the totals reach their 2 s near 500 organizations on
  that computer. Past it they are absent, `PulseMetricsIncomplete` fires, and `api` spends
  no more time than before.
- A scrape holds one of `api`'s processes (2 by default) meanwhile: about 1 second in 30
  with 100 organizations, and at worst about 24 s, under gunicorn's 60 s. A Postgres that
  stops answering in the middle of a statement is outside every limit but gunicorn's.
- Scrapes never hold a second process, but they do not know what the others do: when
  long requests (a "check now", up to 30 s) hold all the others, a scrape takes the last
  one, for about a second and for the page's limit at worst. Refusing the scrape then
  would let whoever sends such requests hide Pulse's numbers from its operator and raise
  `PulseDown`. More processes (`WEB_CONCURRENCY`) make it rarer.
- Measured on a development stack: with Redis stopped the page took 7.7 s and with
  Postgres stopped 11.7 s, the time the name of a stopped container takes to fail.
- `api` reads `PULSE_BACKUP_INTERVAL_HOURS` too, and refuses a value outside 1 to 168.
- A new part of Pulse adds a metric as one line of `METRICS` and one query.

## Known limits

- The `backup` container's own health check does not know `future`: a dump dated after now
  keeps it healthy. `/ready/backups` and its rule tell it.
- The numbers are each process's own, up to 15 s old: two scrapes answered by two
  processes can go back by a few seconds. `pulse_ready` and `pulse_redis_up` can be 25 s
  old when something also polls `/ready/pipeline`, which keeps its signals 10 s.
- With `api` or Postgres down there are no numbers: the scraper's own `up` and
  `PulseMetricsIncomplete` say so. Nothing scrapes until the operator sets it up.
- The time a delivery ended is not stored. `pulse_delivery_failures` counts it from its
  last attempt, so one that ended without any (its destination was deleted) is only in
  `pulse_deliveries`.
- `pulse_check_lag_seconds` is the longest of all: one check lost by a daily monitor
  holds it up for a day.
- The status file is as trustworthy as the `backup` container: it says that a dump was
  made and could be listed, not that it restores (docs/RESTORE.md, the drill).
- The sizes are the database's, not the disk's free space.

## When to revisit

- `PulseMetricsIncomplete` with `over budget` in the log, or a scrape that takes more than
  5 s with everything up: one statement over groups of schemas, or totals written by a
  task with their age beside them.
- A rule fires and there was nothing to do, twice: its number changes, in the file and in
  docs/HEALTH.md.
- acksession needs a number per organization for its own work: an endpoint for operators,
  not a label here.
- Request times or error rates are asked for: those are counters in each process, and
  then a client library earns its place.
- Pulse moves to a platform without shared volumes: the backup's status goes where that
  platform's jobs report.
