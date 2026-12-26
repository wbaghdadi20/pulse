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

### What an off-site copy that is off means

| Option | Gives | Costs |
| --- | --- | --- |
| Not a failure | no change for a host without one | ADR 0052 leaves telling "off outside development" to this signal: a host would run for months with its only copies on the disk they protect |
| **`backups` fails outside development**, chosen (ADR 0052) | nobody forgets it | `/ready/pipeline` answers 503 until the copy is set up, so it can hide a second failure from a poller that sees only the status. The metrics tell them apart |

## Decision

`GET /metrics` answers Prometheus text format 0.0.4 to the holder of
`PULSE_METRICS_TOKEN`: 401 without it, 404 when none is set, never rate limited, never
cached by a proxy. Like the health probes it answers over plain HTTP
([ADR 0042](0042-production-defaults-on-one-compose-host.md)). What each metric says,
its rule and what the rule's number rests on are in
[docs/HEALTH.md](../HEALTH.md#the-metrics).

- **A part that cannot be read is absent and logged.** Never a 500, never a 0 that
  means "unknown", never a total that leaves organizations out.
- **Bounds.** An answer is kept 15 s in each process and the sizes 15 minutes. All
  organizations together have `PULSE_DEPENDENCY_TIMEOUT_S`, and so has each other read.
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
 "offsite": {"last_good_at": 1798284334, "last_good": "pulse-20261226T112534Z.dump", "failing_since": null}}
```

`offsite` is null when the copy is off. A failure to write it is logged and fails no
dump. `/ready/pipeline` gains the signal `backups`: failed when the latest dump or copy
failed, or when the last good one is over `PULSE_BACKUP_INTERVAL_HOURS` plus 2 hours old,
the limit of the container's own health check (ADR 0052). A missing file, dump or copy
fails it outside development.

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

  One of them held 1,000 monitors and 100,000 deliveries, and cost 62 ms by itself.
  Without it, the page with 99 organizations took 902 ms.
- At about 4 ms an organization, the totals reach their 2 s near 500 organizations on
  that computer. Past it they are absent, `PulseMetricsIncomplete` fires, and `api` spends
  no more time than before.
- A scrape holds one of `api`'s processes (2 by default) meanwhile: about 1 second in 30
  with 100 organizations. If every read ran into its limit it would hold it about 22 s,
  under gunicorn's 60 s.
- Measured on a development stack: with Redis stopped the page took 7.7 s and with
  Postgres stopped 11.7 s, the time the name of a stopped container takes to fail.
- `api` reads `PULSE_BACKUP_INTERVAL_HOURS` too, and refuses a value outside 1 to 168.
- A new part of Pulse adds a metric as one line of `METRICS` and one query.

## Known limits

- The numbers are each process's own, up to 15 s old: two scrapes answered by two
  processes can go back by a few seconds.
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
