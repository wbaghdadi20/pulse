# Watching Pulse

For the operator: what tells you that Pulse itself is well, in numbers and in
alerts. What each health endpoint asks, and what Pulse cannot detect about itself,
is in the [README, _Health and readiness_](../README.md#health-and-readiness). What
to do when an alert fires is in [RUNBOOK.md](RUNBOOK.md).

## The backups: `/ready/backups`

`/ready/pipeline` says whether Pulse is monitoring now. `GET /ready/backups` says whether
what is lost could be restored. They are two addresses so that neither hides the other: a
missing off-site copy can last for days, and a worker that stops meanwhile must still turn
an answer from 200 to 503 ([ADR 0066](adr/0066-metrics.md#how-the-backups-answer)).

Anyone gets `{"status": "ok"}` with 200 or `{"status": "degraded"}` with 503. The holder of
`PULSE_METRICS_TOKEN` also gets the state of each kind of copy. In the checkout the stack
runs from:

```bash
grep '^PULSE_METRICS_TOKEN=' .env | sed 's/^PULSE_METRICS_TOKEN=/Authorization: Bearer /' | curl -s -H @- localhost:8100/ready/backups
```

prints, on a host whose off-site copies fail,
`{"status":"degraded","copies":{"dumps":"ok","offsite":"failing"}}`.

This is every state, with its answer outside development and the rule of
`deploy/prometheus/pulse-alerts.example.yml` that fires. One function decides them
(`judge` in `core/backup_status.py`), and `tests/core/test_backup_states.py` holds each line
of the table. "In time" and "too old" are said against `PULSE_BACKUP_INTERVAL_HOURS` plus 2
hours. "None is required" is `PULSE_OFFSITE_BACKUP_REQUIRED=false`.

| Copies | What happened | Told as | Answer | Rule |
| --- | --- | --- | --- | --- |
| dumps | the last good one is in time, and none failed since | `ok` | 200 | none |
| dumps | the latest failed, the last good one is in time | `failing` | 503 | `PulseBackupFailing` |
| dumps | the last good one is too old, and none failed | `late` | 503 | `PulseBackupOld` |
| dumps | the last good one is too old, and the latest failed | `late` | 503 | `PulseBackupOld` |
| dumps | the last good one is dated after now | `future` | 503 | `PulseBackupOld` |
| dumps | none was ever good, the first failed in time | `failing` | 503 | `PulseBackupFailing` |
| dumps | none was ever good, the first failed too long ago | `late` | 503 | `PulseBackupOld` |
| dumps | none was ever made, and none failed | `missing` | 503 | `PulseBackupUnknown` |
| off-site | the last good one is in time, and none failed since | `ok` | 200 | none |
| off-site | the latest failed, the last good one is in time | `failing` | 503 | `PulseOffsiteCopyFailing` |
| off-site | the last good one is too old, and none failed | `late` | 503 | `PulseOffsiteCopyOld` |
| off-site | the last good one is too old, and the latest failed | `late` | 503 | `PulseOffsiteCopyOld` |
| off-site | the last good one is dated after now | `future` | 503 | `PulseOffsiteCopyOld` |
| off-site | none was ever good, the first failed in time | `failing` | 503 | `PulseOffsiteCopyFailing` |
| off-site | none was ever good, the first failed too long ago | `late` | 503 | `PulseOffsiteCopyOld` |
| off-site | none was ever made, and none failed | `missing` | 503 | `PulseOffsiteCopyOff` |
| off-site | a repository is set, its settings are refused, the last good one is in time | `refused` | 503 | `PulseOffsiteCopyFailing` |
| off-site | a repository is set, its settings are refused, none was ever good | `refused` | 503 | `PulseOffsiteCopyFailing` |
| off-site | a repository is set, its settings are refused, the last good one is too old | `late` | 503 | `PulseOffsiteCopyOld` |
| off-site | no repository is set | `off` | 503; 200 when none is required | `PulseOffsiteCopyOff`; none when none is required |
| off-site | this machine only fetches copies | `fetch_only` | 503; 200 when none is required | `PulseOffsiteCopyOff`; none when none is required |
| off-site | `backup` could not say yet whether one is set up | `unknown` | 503 | `PulseOffsiteCopyOff` |
| both | no status from `backup`, or one that cannot be read | `unknown` | 503 | `PulseBackupUnknown`, `PulseOffsiteCopyOff` |

- **Of two that hold, the more urgent is told**: a copy that fails and is too old is `late`.
  The log line and `/metrics` have the times.
- **`off` means that nothing is set up.** A repository whose settings `backup` refuses is
  `refused`: a mistake made while repairing a copy never ends its alarm.
- **`future` means that a clock was wrong**: its age cannot be told, so it is not trusted.
- **In development** (`DJANGO_DEBUG=true`) what is not there does not fail the answer:
  `missing`, `off`, `fetch_only`, `unknown`. What went wrong does.
- `unknown` for the off-site copy alone lasts until the next dump's time at most: `backup`
  then says again what is set up.

**An installation without off-site copies** decides once. While it has not, the answer is
503: its only copies are on the disk they protect. Setting
`PULSE_OFFSITE_BACKUP_REQUIRED=false` in `.env`, then `make up`, says that this is meant: the
answer is 200, a failing dump is seen again, and the token's holder still reads
`"offsite":"off"`. It excuses no copy that is set up. Undo: `true`, then `make up`. Decide
soon: until then a dump that fails changes nothing that anyone without the token can see.

A 200 says that copies exist, not that they restore: that is the drill of
[RESTORE.md](RESTORE.md).

### Who asks which address

| Who | `/ready/pipeline` | `/ready/backups` |
| --- | --- | --- |
| A monitor or a poller | every minute; tell someone at once | every 15 minutes (`interval_s` 900): a failed dump is tried again after 15 minutes, and a late one is already 2 hours late. A first failure can wait for the next working day; `late` cannot, as in the rules below |
| A monitor in Pulse itself | misses a stopped part of Pulse, which it needs ([README, _Pulse watches itself_](../README.md#pulse-watches-itself)) | works: a failed backup stops neither checks nor alerts |
| A script that has just deployed or upgraded | ask 3 minutes after `make up`, and stop on anything but 200: a stopped `scheduler` or `worker` took up to 141 seconds to show | read it and report it, never roll back for it: the deployment did not cause it. `unknown` or `missing` is normal until `backup` has made its first dump |
| A load balancer, Docker's health check | never: `/ready`, `/health` | never |
| Whoever accepts an installation for production | 200 | 200, and a restore that was tried |

Neither needs a login, a rate limit or a metrics system. With one, the metrics below say the
same and since when.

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
| `pulse_ready{signal}` | 1 while that signal of `/ready/pipeline` holds, else 0 | `checking` or `delivering` at 0 for 1 minute (`PulseSignalFailed`). `scheduler` and `redis` have rules of their own below | code: the signals have their own limits ([ADR 0058](adr/0058-readiness-and-pipeline-health.md)); the minute skips one slow answer |
| `pulse_redis_up` | 1 when the broker's and the cache's Redis answer within `PULSE_DEPENDENCY_TIMEOUT_S` | 0 for 1 minute (`PulseRedisDown`) | assumed: a restart of Redis takes seconds. Check: how long yours takes at an upgrade |
| `pulse_queue_length{queue}` | messages waiting for a worker: `celery` (checks and the rest), `scheduler`, `deliveries`. Absent while Redis is down | `celery` above the number of monitors for 10 minutes (`PulseQueueLong`). The two others have no rule: the scheduler's lag and the oldest unsent alert say the same in time | code: a monitor is queued once per interval and that message expires after one, so more messages than monitors means they are not being taken. Assumed: 10 minutes, since the nightly clean-up queues several tasks per organization at 03:00 UTC. Check: the graph at 03:00 |
| `pulse_scheduler_lag_seconds` | how long the monitor due longest has waited to be queued; 0 when none is due | above 60 (`PulseSchedulerLate`) | code: the tick runs every 10 s; six missed are no accident. The same limit as the `scheduler` signal |
| `pulse_check_lag_seconds` | the longest any monitor is past the time its next result was due | above 120 for 10 minutes (`PulseChecksLate`) | code: a check may take 75 s and wait 10 s for a tick, so one slow target cannot reach it; at 120 a monitor checked every minute turns `unknown`. One check lost by a daily monitor raises it for up to a day, so it is not urgent |
| `pulse_missing_checks` | monitors whose last result is past its freshness limit (3 intervals, at least 3 minutes) | above 0 for 5 minutes (`PulseChecksMissing`) | code: each one shows `unknown` to its organization and can raise no alert. Assumed: 5 minutes, for the first results after a restart. Check: how long it stays above 0 after an upgrade |
| `pulse_monitors{state}` | monitors that are `up`, `degraded`, `down`, `unknown` or in `maintenance` | no rule: these are the customers' services | |
| `pulse_invalid_checks` | checks of the last 15 minutes that judged nothing, since Pulse's own network failed | above 0 for 15 minutes (`PulseInvalidChecks`) | code: 15 minutes is the window counted, so a single failure cannot fire it |
| `pulse_deliveries{state}` | alerts `pending`, `sending`, `failed` and `expired`, of those made within `PULSE_DELIVERY_MAX_AGE_HOURS` plus 24 hours | `expired` higher than an hour ago, or above 0 when nothing was read then (`PulseAlertsExpired`). `failed` has no rule: see the reasons | code: an alert expires only when Pulse could not try it in all that time |
| `pulse_oldest_unsent_delivery_seconds` | how long the alert due longest has been due. One waiting for its next try, or behind an earlier one, is not due | above 300 for 1 minute (`PulseAlertsLate`) | code: a message lost by the queue is sent again about 2 minutes after it was due ([ADR 0062](adr/0062-unsent-deliveries.md)). The same 5 minutes as the `delivering` signal, but one stuck alert is enough here |
| `pulse_delivery_attempts{type,outcome}` | tries of the last 15 minutes, `ok` or `failed`, by type of destination | no rule: a customer's broken receiver fails them too. `delivering` counts only the causes no customer can produce | |
| `pulse_delivery_failures{type,reason}` | alerts given up on, last tried in the last hour | reason `send_failed` or `cannot_decrypt` (`PulseAlertsFailedInPulse`) | code: the only two reasons that are Pulse's fault; the others are the receiver's, and its organization sees them in its delivery log |
| `pulse_outgoing_mail{kind,result}` | mail of the last hour, by what became of it | `unavailable` and nothing `sent` (`PulseMailFailing`); any `rate_limited` (`PulseMailHeldBack`) | code: `unavailable` is the relay not answering, never a bad address. With no mail sent all day the first rule can wait for the next message: the relay is not tried until then |
| `pulse_backup_state{copies,state}` | 1 for the state that `dumps` and `offsite` copies are in, 0 for the others: the states of [the table above](#the-backups-readybackups) | each rule names its states there: `failing` for 30 minutes (`PulseBackupFailing`), `late` or `future` (`PulseBackupOld`), `missing` or `unknown` for 1 hour (`PulseBackupUnknown`); off-site `failing` or `refused` for 1 hour (`PulseOffsiteCopyFailing`), `late` or `future` (`PulseOffsiteCopyOld`), and what is not there for 1 hour (`PulseOffsiteCopyOff`) | code: a failed dump is tried again every 15 minutes, so 30 minutes are three tries; restic tries for 15 minutes before it fails, then every 15 minutes. `late` is the limit the `backup` container gives an off-site copy; for the dumps its health check waits two intervals (48 hours at the default), so this tells you first. Assumed: that a dump takes under 2 hours. Check: `duration_s` in the line `dump ... written` of `make logs SERVICE=backup` |
| `pulse_backup_last_success_timestamp_seconds` | when the last good dump finished. Absent when there is none | no rule: it says since when | |
| `pulse_backup_offsite_last_success_timestamp_seconds` | when the newest dump with a checked off-site copy was made. Absent when there is none, or the copy is off | no rule: it says since when | |
| `pulse_backup_offsite_required` | 0 when this installation decided against an off-site copy (`PULSE_OFFSITE_BACKUP_REQUIRED=false`), else 1 | no rule of its own: it keeps `PulseOffsiteCopyOff` quiet where the copy is off on purpose, as `/ready/backups` is | |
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
- **`scrape_timeout`**: at most `scrape_interval`. The page stops reading after 10
  seconds, whatever `PULSE_DEPENDENCY_TIMEOUT_S` allows each read, and answers with what
  it has; a connection or a name that fails can add up to 14. With Redis stopped it
  takes about 8 s, the time its name takes to fail.
- **What one costs**: it occupies one of `api`'s `WEB_CONCURRENCY` processes while it is
  computed, about a second with 100 organizations. ADR 0066 has the measurements and
  where the limit is.
- **One at a time**: a scrape that arrives while another one is computed gets 429 at
  once, so scrapes never hold more than one process. Two scrapers are fine; one that
  meets the other misses one reading. With `WEB_CONCURRENCY=1` a scrape holds the only
  process while it is computed.

### The example alert rules

[`deploy/prometheus/pulse-alerts.example.yml`](../deploy/prometheus/pulse-alerts.example.yml)
has the rules of the table. Each has an `urgency` (`urgent`, or `next-working-day`), a
summary, and the section of the runbook that says what to do. Pulse does not read the
file: copy it, set the number that depends on your installation (`PulseDatabaseLarge`: the
disk), and check it:

```bash
docker run --rm --entrypoint promtool -v "$PWD/deploy/prometheus:/rules:ro" prom/prometheus:v3.9.1 check rules /rules/pulse-alerts.example.yml
```
