# Runbook

For whoever is told that something is wrong with Pulse: one section per alert of
[`deploy/prometheus/pulse-alerts.example.yml`](../deploy/prometheus/pulse-alerts.example.yml),
with what it means, what to look at, in order, and what to do. What each number is and
why it is worrying: [HEALTH.md](HEALTH.md).

Every command is typed on the host, in the checkout the stack runs from. On a host
that runs a release, type `deploy/release compose` in place of `docker compose`.
`make logs` follows a service's log until Ctrl-C.

**Look at everything at once first.** Several alerts often have one cause, and Postgres
or Redis explains all the others:

```bash
docker compose ps --all
curl -s localhost:8100/ready
```

The first lists the containers, with their health; the second says whether Postgres and
Redis answer the API.

## Pulse does not answer

`PulseDown`. Nobody can use the API, and no other alert can fire. Checks and alerts may
still run: they do not need `api`.

1. `curl -s -o /dev/null -w '%{http_code}\n' localhost:8100/health` on the host.
   `200`: Pulse answers here, so look at what is between it and the scraper: the
   network, the proxy, or the scraper's own error (400: its host name is not in
   `DJANGO_ALLOWED_HOSTS`; 401: another token; 404: no `PULSE_METRICS_TOKEN` in `.env`;
   429: another scrape was under way, each time: a second scraper, or one that asks
   again before its answer).
2. No answer: `docker compose ps --all`. `api` restarting or stopped: `make logs SERVICE=api` ends
   with why. A setting it refuses is named by its code
   ([CONFIGURATION.md](CONFIGURATION.md)).
3. `api` stopped with no error: `make up`. Undo: `make down` stops the whole stack.
4. It was killed: [DEBUGGING.md, _A container was killed for its memory_](../DEBUGGING.md#a-container-was-killed-for-its-memory).

## Redis is down

`PulseRedisDown`. No check is queued, no alert is sent, and the API answers 500. Alerts
already recorded wait in Postgres and go once Redis is back.

1. `docker compose ps --all`. `redis` stopped: `make up`, which starts it with its data. Undo:
   `make down` stops the whole stack.
2. `redis` restarting: `make logs SERVICE=redis`, then
   [DEBUGGING.md, _A container was killed for its memory_](../DEBUGGING.md#a-container-was-killed-for-its-memory).
3. `redis` healthy: `make logs SERVICE=api` has the line `pipeline: the broker's Redis did
   not answer` or `the cache's`: compare `CELERY_BROKER_URL` or `PULSE_REDIS_URL` in
   `.env` with where Redis is.

## Checks are not queued

`PulseSchedulerLate`. No service is being checked, so a customer's outage goes unseen.

[DEBUGGING.md, _`/ready/pipeline` answers 503_](../DEBUGGING.md#readypipeline-answers-503),
the row `scheduler`: `scheduler` or `beat` is stopped, or one organization's tick fails.
A stopped container starts again with `make up`. Missed checks are not made up.

## A signal fails

`PulseSignalFailed`, with the signal in its label. `checking`: checks are queued and
none ends. `delivering`: alerts are not sent, or a relay, Slack or every receiver is
unreachable.

[DEBUGGING.md, _`/ready/pipeline` answers 503_](../DEBUGGING.md#readypipeline-answers-503)
has the reason in the log and a row for each. If every signal fails with
`could not be computed`, Postgres is down: _Some metrics are missing_, below.

## Results are late or missing

`PulseChecksMissing`, `PulseChecksLate`, `PulseQueueLong`. Checks run, but not in time.

1. `PulseSchedulerLate` or `PulseSignalFailed` fires too: start there. It is the cause.
2. Read `pulse_queue_length{queue="celery"}` in `/metrics` twice, a minute apart
   ([HEALTH.md, _The metrics_](HEALTH.md#the-metrics)).
   - **It grows**: the worker takes less than is queued. `docker stats --no-stream`
     shows whether `worker` is short of processor or memory. Many monitors on targets
     that answer slowly fill its processes too. More processes:
     `PULSE_WORKER_CONCURRENCY` in `.env` with `PULSE_WORKER_MEMORY` to match
     ([CONFIGURATION.md](CONFIGURATION.md)), then `make up`. Undo: the old values, then
     `make up`.
   - **It is near 0**: results are not recorded. `make logs SERVICE=worker` shows the
     errors.
3. `PulseChecksLate` alone, with nothing missing: one check was lost, of a monitor with a
   long interval. Its next one clears it. Nothing to do.

## Checks are invalid

`PulseInvalidChecks`. Pulse could not reach the network from its own side, so the checks
judged nothing: no monitor turned `down` for it, and none was really checked.

1. `docker compose exec worker python -c "import socket; print(socket.getaddrinfo('example.com', 443)[0][4])"`
   prints an address, or the error: the name server the host gives its containers is the
   usual cause.
2. An address: the host's way out, its firewall or its provider.
   [ADR 0057](adr/0057-pulse-side-network-failures.md) says which failures count.

## Alerts are not sent

`PulseAlertsLate`, `PulseAlertsExpired`. Someone was not told of an outage.

1. `docker compose ps --all`. `deliveries` stopped: `make up`. What waits is sent by itself, up to
   `PULSE_DELIVERY_MAX_AGE_HOURS` after its event.
2. `deliveries` runs: [DEBUGGING.md, _An alert did not reach a destination_](../DEBUGGING.md#an-alert-did-not-reach-a-destination).
3. Expired: they were not sent and will not be. An owner or admin of the organization
   sees them in its delivery log (`?status=expired`) and can send each again. Tell them.

## Alerts fail inside Pulse

`PulseAlertsFailedInPulse`, with the reason in its label.

- `cannot_decrypt`: a destination's secret does not open with this host's key.
  [DEBUGGING.md, _A secret does not open_](../DEBUGGING.md#a-secret-does-not-open).
- `send_failed`: a fault in Pulse while sending. `make logs SERVICE=deliveries` has a line
  `delivery_send_failed` with the kind of error. It is a bug: report it with that line.

The organization can send each one again once the cause is gone.

## Mail does not go out

`PulseMailFailing`, `PulseMailHeldBack`. Invitations and password resets do not arrive,
nor do alerts to email destinations.

- Failing: [DEBUGGING.md, _Mail is not arriving_](../DEBUGGING.md#mail-is-not-arriving),
  from its first command.
- Held back: more mail than a limit allows, `PULSE_EMAIL_MAX_PER_MINUTE` for everyone or
  an organization's `emails_per_hour`. Alerts held back are sent later. If the relay
  allows more, raise the setting in `.env`, then `make up`; undo: the old value, then
  `make up`.

## Backups fail or are old

`PulseBackupFailing`, `PulseBackupOld`, `PulseBackupUnknown`, or `/ready/backups` answering
503. What it says to the holder of the metrics token
([HEALTH.md, _The backups_](HEALTH.md#the-backups-readybackups)) tells which copies: `dumps`
is this section, `offsite` the next. Until it is solved, losing
the database loses everything since the last good dump.

1. `docker compose exec backup python3 backup.py health` says which dump was the last,
   and since when they fail.
2. `make logs SERVICE=backup` has the reason, in the line `dump failed`. Usual causes:
   Postgres is down, or the disk is full (`df -h`).
3. `backup` stopped: `make up`.
4. Once the cause is gone, `make backup` makes a dump now, and the alert clears within a
   minute. It adds one file, which goes with the others after `PULSE_BACKUP_KEEP_DAYS`.
5. Unknown, though step 1 shows a good dump: `api` cannot read the file `backup` leaves.
   `docker compose exec api cat /backup-status/status.json` prints it, or why not. A
   `backup` or `api` from before the volume `backup-status` existed is replaced by
   `make up`.
6. `future`: the clock was ahead when the last good dump ended. Once `date -u` on the host
   is right, `docker compose restart backup` makes the schedule count from the right time,
   and makes a dump now if the last rightly dated one is too old. Nothing to undo. The dump
   with the wrong date stays, and is the one that `latest` restores: name the file you want.

## The off-site copy fails or is old

`PulseOffsiteCopyFailing`, `PulseOffsiteCopyOld`, `PulseOffsiteCopyOff`. The dumps on the
host are fine; losing the host would lose them too.

- Failing or old: [DEBUGGING.md, _Backups unhealthy: the off-site copy_](../DEBUGGING.md#backups-unhealthy-the-off-site-copy)
  has a row for each message.
- `refused`: a setting in `.env.backup` cannot work, and no copy is made until it is
  corrected. `make logs SERVICE=backup` names it in the line `off-site settings refused`;
  then `make up`.
- `fetch_only`: `PULSE_BACKUP_OFFSITE_FETCH_ONLY` is for a machine that rehearses a restore.
  On any other, remove it from `.env.backup`, then `make up`.
- Off: no storage is set. [README, _The off-site copy_](../README.md#the-off-site-copy)
  sets it up. If a host has none on purpose, set `PULSE_OFFSITE_BACKUP_REQUIRED=false` in
  `.env`, then `make up`: the rule and `/ready/backups` stop failing for it. Undo: `true`,
  then `make up`.

## The database is large

`PulseDatabaseLarge`. Nothing is broken yet: a full disk stops every check and every
dump.

1. `df -h` on the host: how much is left, whatever the database's size.
2. `pulse_largest_table_bytes` in `/metrics` says which table it is.
   `checks` grows with the number of monitors and how often each is checked, and keeps
   `PULSE_RAW_CHECK_DAYS`; `check_hours` keeps 91 days.
3. Steady growth: more disk, then a higher number in the rule. A sudden jump: the nightly
   clean-up may have stopped; `make logs SERVICE=worker` around 03:00 UTC.

## Some metrics are missing

`PulseMetricsIncomplete`. The API runs, but the numbers Postgres holds could not be read.
Every other rule on them is silent meanwhile.

1. `curl -s localhost:8100/ready`. `"database":"failed"`: Postgres is down. `docker compose ps --all`,
   then `make logs SERVICE=postgres`. Stopped: `make up`.
2. Postgres answers: `make logs SERVICE=api` has `metrics: organizations could not be
   read` or `metrics: Postgres was not read`, with why. `over budget after N organization(s)` or `no time left`: Postgres is
   slow or something holds its tables. Look for what else runs (`make backup`, a restore,
   a migration) and let it end: the numbers come back by themselves. Do not raise
   `PULSE_DEPENDENCY_TIMEOUT_S` for it: every request would wait longer for a Postgres
   that does not answer.
3. Nothing else runs, and it is so every time: the installation has outgrown 2 seconds
   ([ADR 0066](adr/0066-metrics.md#consequences) has the numbers). Set
   `PULSE_DEPENDENCY_TIMEOUT_S=4` in `.env`, then `make up`; undo: the old value, then
   `make up`. More does not help: the page has 10 seconds in all, and two signals visit
   every organization before the totals do. Then see ADR 0066, _When to revisit_.
