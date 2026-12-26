# Watching Pulse

For the operator: what tells you that Pulse itself is well, in numbers and in
alerts. What each health endpoint asks, and what Pulse cannot detect about itself,
is in the [README, _Health and readiness_](../README.md#health-and-readiness). What
to do when an alert fires is in [RUNBOOK.md](RUNBOOK.md).

## The metrics

`GET /metrics` answers Pulse's numbers in Prometheus text format, to the holder of
`PULSE_METRICS_TOKEN` ([ADR 0066](adr/0066-metrics.md)). Without the token, or with a
wrong one, it answers 401; with no token set on the server, 404. In the checkout the
stack runs from:

```bash
grep '^PULSE_METRICS_TOKEN=' .env | sed 's/^PULSE_METRICS_TOKEN=/Authorization: Bearer /' | curl -s -H @- localhost:8100/metrics
```

- **They are totals over every organization.** No label names one, and none holds
  anything an organization wrote.
- **They are read from Postgres when asked**, not counted by a worker, so they keep
  telling the truth while a worker is stopped. Each API process keeps an answer 15
  seconds, and the sizes 15 minutes.
- **A number that cannot be read is absent**, never 0 and never a part of the total.
  The rest answers, and the reason is a WARNING in the API's log.

### What each says, and when to worry

The rules are those of the example file below. "Why this number" names what it
rests on: **code** is a limit in Pulse, so it changes only with Pulse; **assumed** is a
starting point, with how to check it on your installation.

| Metric | What it says | Worrying (rule) | Why this number |
| --- | --- | --- | --- |
| `pulse_ready{signal}` | 1 while that signal of `/ready/pipeline` holds, else 0 | `checking` or `delivering` at 0 for 1 minute (`PulseSignalFailed`). `scheduler`, `redis` and `backups` have rules of their own below | code: the signals have their own limits ([ADR 0058](adr/0058-readiness-and-pipeline-health.md)); the minute skips one slow answer |
| `pulse_redis_up` | 1 when the broker's and the cache's Redis answer within `PULSE_DEPENDENCY_TIMEOUT_S` | 0 for 1 minute (`PulseRedisDown`) | assumed: a restart of Redis takes seconds. Check: how long yours takes at an upgrade |
| `pulse_queue_length{queue}` | messages waiting for a worker: `celery` (checks and the rest), `scheduler`, `deliveries`. Absent while Redis is down | `celery` above the number of monitors for 10 minutes (`PulseQueueLong`). The two others have no rule: the scheduler's lag and the oldest unsent alert say the same in time | code: a monitor is queued once per interval and that message expires after one, so more messages than monitors means they are not being taken. Assumed: 10 minutes, since the nightly clean-up queues several tasks per organization at 03:00 UTC. Check: the graph at 03:00 |
| `pulse_scheduler_lag_seconds` | how long the monitor due longest has waited to be queued; 0 when none is due | above 60 (`PulseSchedulerLate`) | code: the tick runs every 10 s; six missed are no accident. The same limit as the `scheduler` signal |
| `pulse_check_lag_seconds` | the longest any monitor is past the time its next result was due | above 120 for 10 minutes (`PulseChecksLate`) | code: a check may take 75 s and wait 10 s for a tick, so one slow target cannot reach it; at 120 a monitor checked every minute turns `unknown`. One check lost by a daily monitor raises it for up to a day, so it is not urgent |
| `pulse_missing_checks` | monitors whose last result is past its freshness limit (3 intervals, at least 3 minutes) | above 0 for 5 minutes (`PulseChecksMissing`) | code: each one shows `unknown` to its organization and can raise no alert. Assumed: 5 minutes, for the first results after a restart. Check: how long it stays above 0 after an upgrade |
| `pulse_monitors{state}` | monitors that are `up`, `degraded`, `down`, `unknown` or in `maintenance` | no rule: these are the customers' services | |
| `pulse_invalid_checks` | checks of the last 15 minutes that judged nothing, since Pulse's own network failed | above 0 for 15 minutes (`PulseInvalidChecks`) | code: 15 minutes is the window counted, so a single failure cannot fire it |
| `pulse_deliveries{state}` | alerts `pending`, `sending`, `failed` and `expired`, of those made within `PULSE_DELIVERY_MAX_AGE_HOURS` plus 24 hours | `expired` higher than an hour ago (`PulseAlertsExpired`). `failed` has no rule: see the reasons | code: an alert expires only when Pulse could not try it in all that time |
| `pulse_oldest_unsent_delivery_seconds` | how long the alert due longest has been due. One waiting for its next try, or behind an earlier one, is not due | above 300 for 1 minute (`PulseAlertsLate`) | code: a message lost by the queue is sent again about 2 minutes after it was due ([ADR 0062](adr/0062-unsent-deliveries.md)). The same 5 minutes as the `delivering` signal, but one stuck alert is enough here |
| `pulse_delivery_attempts{type,outcome}` | tries of the last 15 minutes, `ok` or `failed`, by type of destination | no rule: a customer's broken receiver fails them too. `delivering` counts only the causes no customer can produce | |
| `pulse_delivery_failures{type,reason}` | alerts given up on, last tried in the last hour | reason `send_failed` or `cannot_decrypt` (`PulseAlertsFailedInPulse`) | code: the only two reasons that are Pulse's fault; the others are the receiver's, and its organization sees them in its delivery log |
| `pulse_outgoing_mail{kind,result}` | mail of the last hour, by what became of it | `unavailable` and nothing `sent` (`PulseMailFailing`); any `rate_limited` (`PulseMailHeldBack`) | code: `unavailable` is the relay not answering, never a bad address. With no mail sent all day the first rule can wait for the next message: the relay is not tried until then |
| `pulse_backup_last_success_timestamp_seconds` | when the last good dump finished | older than `PULSE_BACKUP_INTERVAL_HOURS` plus 2 hours (`PulseBackupOld`); absent (`PulseBackupUnknown`) | code: the limit of the `backup` container's own health check. The rule says 3 hours, for hourly dumps: change it with the interval |
| `pulse_backup_failing` | 1 while dumps have failed since the last good one | 1 for 30 minutes (`PulseBackupFailing`) | code: a failed dump is tried again every 15 minutes, so three tries failed |
| `pulse_backup_offsite_last_success_timestamp_seconds` | when the newest dump with a checked off-site copy was made. Absent when the copy is off | as the dumps (`PulseOffsiteCopyOld`); absent (`PulseOffsiteCopyOff`) | as the dumps |
| `pulse_backup_offsite_failing` | 1 while off-site copies have failed since the last good one. Absent when the copy is off | 1 for 1 hour (`PulseOffsiteCopyFailing`) | code: restic already tries for 15 minutes before it fails, then every 15 minutes |
| `pulse_database_bytes` | the size of Pulse's database | above half of the disk that holds the database and the dumps (`PulseDatabaseLarge`: 20 GB, for a disk of 40) | assumed: the other half is for a week of dumps and a restore beside the running database. Check: `docker system df -v` for both volumes |
| `pulse_largest_table_bytes{table}` | the size of `checks`, `check_hours`, `deliveries` and `delivery_attempts` with their indexes | no rule: it says which table grew | |

`PulseDown` fires when the page does not answer at all, and `PulseMetricsIncomplete`
when it answers without the numbers Postgres holds. Together they cover the rules
above, which stay silent when their metric is absent.

**The sizes are not free disk space.** Logs, images and other software fill a disk
while the database is small. Watch the host's free disk with the host's own tools.

**What to expect of the database's size.** A check is about 190 bytes with its indexes
(measured on 2026-12-26: 7,200 checks in 1.34 MB) and is kept `PULSE_RAW_CHECK_DAYS`
(7), so 500 monitors checked every minute settle at about 1 GB of `checks`.

### Scraping it

Any tool that reads Prometheus's format can collect them. For Prometheus itself, with
the token in a file only Prometheus reads:

```yaml
scrape_configs:
  - job_name: pulse
    scrape_interval: 30s
    scrape_timeout: 25s
    authorization:
      credentials_file: /etc/prometheus/pulse-metrics-token
    static_configs:
      - targets: ["api:8000"]
```

- The job is named `pulse`: the example rules use that name.
- The host in `targets` must be in `DJANGO_ALLOWED_HOSTS`, or Pulse answers 400. Inside
  the host that is `api`, or `localhost` on port 8100. `/metrics` answers over plain
  HTTP there even with `PULSE_HTTPS` on; from another machine, scrape it through the
  TLS proxy (`scheme: https`), or the token travels in the clear.
- **`scrape_interval`**: under 15 seconds gives the same answer again. The shortest
  rule waits a minute, so 30 seconds gives it two readings.
- **`scrape_timeout`**: at most `scrape_interval`. Each read has a limit of its own of
  `PULSE_DEPENDENCY_TIMEOUT_S` (2 s); if every one ran into it, the page would take
  about 22 s. With Redis stopped it takes about 8 s, the time its name takes to fail.
- **What one costs**: it occupies one of `api`'s `WEB_CONCURRENCY` processes while it is
  computed. The time grows with the number of organizations; ADR 0066 has the
  measurements and where the limit is.

### The example alert rules

[`deploy/prometheus/pulse-alerts.example.yml`](../deploy/prometheus/pulse-alerts.example.yml)
has the rules of the table. Each has an `urgency` (`urgent`, or `next-working-day`), a
summary, and the section of the runbook that says what to do. Pulse does not read the
file: copy it, set the three numbers that depend on your installation (`PulseBackupOld`
and `PulseOffsiteCopyOld`: the interval; `PulseDatabaseLarge`: the disk), and check it:

```bash
docker run --rm --entrypoint promtool -v "$PWD/deploy/prometheus:/rules:ro" prom/prometheus:v3.9.1 check rules /rules/pulse-alerts.example.yml
```
