# Upgrading from v0.2.0

## Before upgrading: breaking changes and required actions

**One new required variable, `PULSE_SECRETS_KEY`, and two to remove; alerts no longer go to `PULSE_WEBHOOK_URL`, and
each webhook receiver needs a change before the upgrade ([Webhook receivers](#webhook-receivers)); the API is not
backward-compatible with v0.2.0 for an installation that sends mail. No planned stop: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**

### Configuration

- **Set `PULSE_SECRETS_KEY` before upgrading.** It is new and required: blank or missing, `api`, `worker`,
  `deliveries`, `scheduler` and `beat` stop at start, naming it. It seals every secret Pulse keeps in the
  database: destinations' webhook URLs and secrets, Slack URLs and second-factor secrets. Make one on the host
  and keep a copy where the other keys are kept, never with the dumps
  ([CONFIGURATION.md → The secrets key](../CONFIGURATION.md#the-secrets-key)):
  `python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"`.
  `PULSE_SECRETS_KEY_PREVIOUS` stays blank until the key is ever changed.
- **Sign-up without an invitation is closed by default (`PULSE_SIGNUP`).** A `.env` without the line answers
  403 `signup_closed` to every `POST /signup` without an invite's token; invitations, existing accounts and
  their organizations work as before. To keep public sign-up, add `PULSE_SIGNUP=open` to `.env` before starting
  the new version. Closed, the operator creates each new organization with `make create-organization`
  ([OPERATIONS.md → Onboarding a customer organization](../OPERATIONS.md#onboarding-a-customer-organization)). Any other
  value stops the services at start (`pulse.E024`). Undo: change the line, then `make up`.
- **Remove `PULSE_WEBHOOK_TIMEOUT_S` and `PULSE_ALERT_MAX_ATTEMPTS` from `.env`.** Nothing reads them now, and
  each one left is a warning (`pulse.W002`, `pulse.W003`) that fails `make deploy-check`
  ([DEPLOY.md → Running one](../DEPLOY.md#running-one), step 2, has the command). v0.2.0 reads both with a
  default of 5, so a rollback starts without them; add them back only if they held other values.
- **Keep `PULSE_WEBHOOK_URL` and `PULSE_WEBHOOK_SECRET` until the next release.** v0.2.0 needs them to start on
  a rollback. While `PULSE_WEBHOOK_URL` is set, every start and `make deploy-check` print the information
  `pulse.I001` (the setting sends nothing now); `make deploy-check` passes and ends
  `System check identified 1 issue (2 silenced).`
- **New optional variables, each with a default** (`.env.production.example` lists them; what each does is in
  [CONFIGURATION.md](../CONFIGURATION.md)): mail (`PULSE_EMAIL_*`, `PULSE_PUBLIC_URL`, the
  password reset limits; a blank `PULSE_EMAIL_HOST` keeps mail off, as in v0.2.0), deliveries
  (`PULSE_DELIVERY_TIMEOUT_S`, `PULSE_DELIVERY_RETRY_MINUTES`, `PULSE_DELIVERY_MAX_AGE_HOURS`), destinations
  (`PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`, `PULSE_SLACK_WEBHOOK_BASE`), deleting (`PULSE_GRACE_DAYS`, 30,
  `PULSE_PURGE_ENABLED`, `PULSE_SLUG_REUSE_DAYS`), `PULSE_DAILY_ROLLUP_DAYS`, `PULSE_LOW_COVERAGE_PERCENT`,
  `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR`, `PULSE_METRICS_TOKEN`. A value outside its bounds stops the services at
  start, naming it.
- **New variables read by Compose on a release host, each with a default**: `PULSE_REGISTRY` (a mirror the
  images are pulled from instead; unset, each comes from where its release published it), the memory limits `PULSE_API_MEMORY`, `PULSE_WORKER_MEMORY`, `PULSE_DELIVERIES_MEMORY`,
  `PULSE_SCHEDULER_MEMORY`, `PULSE_BEAT_MEMORY`, `PULSE_REDIS_MEMORY` and `PULSE_BACKUP_MEMORY`, and
  `PULSE_WORKER_CONCURRENCY`.
- **Check what stands in front of Pulse.** What it must do is now written down, with a check for each
  ([DEPLOY.md → What must stand in front of Pulse](../DEPLOY.md#what-must-stand-in-front-of-pulse)). One was never said
  before and holds for v0.2.0 too: it must take each request and each answer whole, since two slow connections stop the
  API otherwise.
- **Move a proxy that runs in a container from `pulse_default` to `pulse_edge`, after the upgrade.** v0.2.0's README had it
  join `pulse_default`, where it also reaches Postgres and Redis. It goes on working there, so nothing reminds you.
  `docker network connect pulse_edge <its container>`, then `docker network disconnect pulse_default <its container>`, then
  restart it, so that it looks `api` up again; its own Compose file, if it has one, names the network too. Undo: the same with
  the two names exchanged.
- **Container logs now have a limit, and Compose chooses the log driver (`PULSE_LOG_DRIVER`, default `local`).**
  Docker keeps the newest 100 MB of each container's log; v0.2.0 left the choice to the host, whose usual default,
  `json-file`, deletes nothing. Two hosts must act before the upgrade
  ([OPERATIONS.md → How long logs are kept](../OPERATIONS.md#how-long-logs-are-kept)):
  - `docker info --format '{{.LoggingDriver}}'` prints another driver than `json-file` or `local`: Pulse's logs go to a
    store of yours, and would stop going there. Set `PULSE_LOG_DRIVER` to that name in `.env`; the options in
    `/etc/docker/daemon.json` still apply.
  - an agent reads Docker's log files: set `PULSE_LOG_DRIVER=json-file`, with a limit in `/etc/docker/daemon.json`.

  **A healthy check no longer writes a log line.** An alarm or a script that waits for `outcome=up`, or for Celery's
  `received` and `succeeded` lines of `run_check`, in the worker's log finds nothing: use `/ready/pipeline`
  ([OPERATIONS.md → What a check writes](../OPERATIONS.md#what-a-check-writes)).

  The upgrade replaces the containers, and Docker deletes the old ones' logs with them: save first what you still
  need, before the checkout moves to the new version:
  `(umask 077; docker compose -f compose.yaml -f compose.release.yaml logs --no-color api worker beat > pulse-v0.2.0.log)`,
  a file only you can read. Not `postgres`'s, which can hold password hashes (_Database and migration_, below).
- **The template's `PULSE_BACKUP_INTERVAL_HOURS` is now 1** (hourly). An existing `.env` keeps its own value;
  change it if hourly dumps are wanted. Off-site copies are optional, set in `.env.backup`
  ([ADR 0052](../adr/0052-offsite-backups.md)).

### Application and API

- **Not backward-compatible with v0.2.0 when Pulse sends mail.** `POST /t/<slug>/invites/` then answers 201 with
  `token` null and `mail_status` `queued`: the person gets the token by mail. A client that reads `token` from
  that answer gets null. Without mail (`PULSE_EMAIL_HOST` blank) the answer holds the token as before, with
  `mail_status` `not_sent` ([ADR 0050](../adr/0050-mail-that-carries-a-token.md)).
- **Alerts go to each organization's destinations, no longer to `PULSE_WEBHOOK_URL`**
  ([ADR 0054](../adr/0054-delivery-per-destination.md)). After the upgrade, the owner or an admin of each
  organization creates its destinations ([README → Alert destinations](../../README.md#alert-destinations)):
  until it has one, its alerts go nowhere, and an incident that opened meanwhile is not announced later.
  [After upgrading](#after-upgrading-who-is-not-alerted-yet) lists the organizations without one. What a webhook
  receiver must change, before the upgrade too, is in [Webhook receivers](#webhook-receivers). An
  alert v0.2.0 made and had not sent yet goes to the destinations the organization has when the new version picks it up.
  An incident open across the upgrade gets no ending: its opening went to the old receiver, and no destination was told.
  An organization's deliveries make at most 600
  attempts an hour, retries included; past that an alert waits for its turn, late and not given up. So does an alert by mail past the 100 mails an
  hour of its organization or `PULSE_EMAIL_MAX_PER_MINUTE`. Undo: the
  previous version, whose alerts go to `PULSE_WEBHOOK_URL` again; deliveries still pending wait until the next
  upgrade.
- **Owners and admins must set up a second factor before they change anything**
  ([ADR 0056](../adr/0056-mfa.md)). From the upgrade, every owner and admin can read and set up a second factor
  only: every change, and the member list, invites, keys and destinations, answer 403
  `mfa_enrollment_required` until they do (`POST /me/mfa`, then its confirmation). Members, leads and API keys
  are not asked. A script acting as an owner or admin with a password moves to an API key or sets up a factor.
- **A deleted monitor is kept 30 days, then purged** ([ADR 0048](../adr/0048-soft-deleted-monitors.md)). v0.2.0
  erased it at once. Now `DELETE /t/<slug>/monitors/<id>/` hides it and frees its name, whoever may delete it can
  restore it until its `purge_after`, and the night after that the purge removes it. Destinations and organizations
  follow the same rule. To keep deleted data for less time, set `PULSE_GRACE_DAYS` (1 to 90) before upgrading: it
  counts for deletions made from then on, and each one keeps the deadline it was given. An installation built from
  untagged `main` whose `.env` says `PULSE_GRACE_DAYS=7` keeps 7 until the line is changed. The setting is how long
  something can be restored, not how long raw checks or backups are kept
  ([OPERATIONS.md → What the grace period keeps](../OPERATIONS.md#what-the-grace-period-keeps)).
- **One "check now" at a time in an organization**, and `WEB_CONCURRENCY` - 1 in the installation
  ([ADR 0010](../adr/0010-check-deadline.md)): with no place free, `POST …/check/` answers 429 with `Retry-After: 5` and
  `limit` `checks_now_at_once`. Before, two on slow targets stopped the API. A script that checks several monitors calls
  them one after another. `WEB_CONCURRENCY` must now be from 1 to 50 (`pulse.E046`).
- **Slow DNS no longer holds the API** ([ADR 0015](../adr/0015-ssrf-guard.md)). The host of a new or changed monitor or
  destination is looked up for 2 seconds at most. After that the monitor is saved, as one whose host does not resolve; the
  destination answers 400. Both can answer 429 with `Retry-After`: `slow_lookups_at_once` while Pulse is busy with slow
  ones, `lookup_seconds_per_minute` past 10 seconds of lookups a minute for one person or key, or 15 for
  their organization. Both answer 503 while Redis is down. A script that creates many honours `Retry-After`.
- **New values in answers.** A client that rejects values it does not know must accept: `invalid` in a check's
  `outcome` and `tls` in its `error_type` (monitor answers and `POST …/check/`), `unknown` in a monitor's
  `state` on `GET /t/<slug>/status`, and `password_reset` and the `mfa_*` actions in `GET /me/activity`.
- **`p95_latency_ms` over 7 days is a time a check really took**, in a monitor's `uptime/` and `breakdown/`
  ([ADR 0024](../adr/0024-check-retention.md)). v0.2.0 interpolated between two checks; the 7-day figure now
  follows the rule the 30- and 90-day ones already did. No field changes and nothing is to be done, but the
  figure can move at the upgrade with no change in the service: 19 checks of 100 ms and one timeout of 30 s gave
  1,595 and give 100; checks of 100, 200 and 300 ms gave 290 and give 300.
- **Uptime counts time, not checks** ([ADR 0065](../adr/0065-reports-by-time.md)). Each check now stands for the time
  until the next one, at most its interval and 10 s, so changing `interval_s` no longer re-weights the past: two hours
  down at one check a minute, then checks every 10 s for the rest of the month, gave 99.94% and give 99.72%.
  `uptime_percent`, `maintenance_percent`, the breakdown's `slow_percent` and the public page can move at the upgrade
  with no change in the service. Nothing is to be done.
  - A window starts at the top of its first hour, the 7-day one too, so it can hold up to an hour more than before.
  - `slow_percent` leaves maintenance out.
  - Hours summed up by v0.2.0 kept no times. Each is shared out by its checks (6 of 60 down is 6 minutes), so checks
    lost in them do not show; a check of a monitor slower than hourly also covers the hours until its next one. The
    report names the day they end.
- **Faults that come and go open incidents, and end later** ([ADR 0004](../adr/0004-incident-detection.md), amended
  2026-12-25). An incident now also opens when 9 of a monitor's last 30 checks failed, or were slow; v0.2.0 needed
  `PULSE_FAIL_THRESHOLD` in a row.
  - **Expect alerts within minutes of the upgrade**: every monitor that already fails, or is slow in, 3 checks of 10
    opens an incident and alerts at once. They are real faults that v0.2.0 did not report. To see them before, look for
    monitors with a 7-day uptime under 90%, or a `slow_percent` over 10, and no incident.
  - An incident that opened that way, or within 30 checks of the monitor's previous one, ends after 10 passing checks in
    a row, not `PULSE_OK_THRESHOLD`. An ordinary outage opens and ends as before. Monitors slower than 5.6 hours use
    smaller numbers ([CONFIGURATION.md → Slow monitors](../CONFIGURATION.md#slow-monitors)).
  - An incident open across the upgrade ends after `PULSE_OK_THRESHOLD` passes, as v0.2.0 would end it.
  - Its cause can read `9 of the last 17 checks failed`, or `9 of the last 17 answers slower than 800 ms (monitor)`: a
    receiver that reads causes must accept both. `downtime_seconds` is still the incident's length, which for these is
    longer than the time the service was down.
  - The answer to `POST /t/<slug>/monitors/<id>/incidents/` has seven more fields: `pattern`, `recovery_passes`,
    `first_failed_at`, `error_type`, `status_code`, `fail_threshold` and `interval_s`. A request cannot set them.
  - While v0.2.0 and the new workers run together, a v0.2.0 worker still ends any incident after
    `PULSE_OK_THRESHOLD` passes, so a monitor that flaps can alert several times until the upgrade is over.
- **Checks and webhooks carry a name of their own** ([ADR 0001](../adr/0001-shared-http-clients.md), amended
  2026-12-28). v0.2.0 sent the HTTP library's `User-Agent`, `python-httpx/<version>`. Now a check sends
  `Pulse-UptimeCheck`, and a webhook or Slack request `Pulse-Webhook`. Before upgrading, ask whoever runs the
  monitored services and the receivers whether a firewall rule or log filter matches the old value, and have the
  new ones added next to it: a firewall that lets only the old one through refuses the checks, and the monitor
  goes `down`. Anyone can send these names: README, _The name Pulse's requests carry_, says how to match them
  safely. Remove the old value once a rollback is ruled out.
- **"Check now" no longer counts** ([ADR 0002](../adr/0002-layering.md), amended 2026-12-25).
  `POST /t/<slug>/monitors/<id>/check/` calls the URL and answers what it found, and records nothing: uptime,
  latency, coverage, targets, the status page, incidents and alerts come from scheduled checks only. Its answer
  keeps its fields and adds `recorded` (always `false`), `state`, `open_incidents` and `next_check_at`.
  - A script that called it to add checks, or to open or close an incident, no longer does. An incident ends when
    enough scheduled checks in a row pass (the monitor's `time_to_resolve_s`). To confirm a repair sooner on a slow
    monitor, shorten its `interval_s`: it is due at once if its last result is older than the new interval.
  - Manual checks made before the upgrade stay in the figures: 7 days in the raw checks
    (`PULSE_RAW_CHECK_DAYS`), 91 days in the hourly sums, 400 days in the daily ones (`PULSE_DAILY_ROLLUP_DAYS`).
    They were stored like scheduled ones, so Pulse cannot tell them apart or remove them. An `api` still on v0.2.0
    during the upgrade, or after a rollback, records them as before.
- **More addresses are refused as internal** ([ADR 0015](../adr/0015-ssrf-guard.md)): `fec0::/10`, and the
  platform services of Azure (`168.63.129.16`), IBM Cloud (`161.26.0.0/16`, `166.8.0.0/14`) and Google Cloud
  (`199.36.153.4/30`, `199.36.153.8/30`, `2600:2d00:2:1000::/56`, `2600:2d00:2:2000::/56`). A new or changed
  monitor there is a 400; checks of an existing one fail with `blocked`.
- **An allowed private host opens private addresses only** ([ADR 0071](../adr/0071-addresses-no-allow-list-opens.md)).
  Three kinds of host v0.2.0 checked are refused: a new or changed monitor there is a 400, checks of an existing one fail
  with `blocked`, which opens an incident, and a destination there gets no alert (`blocked_address`):
  - a host in `PULSE_ALLOWED_PRIVATE_HOSTS` on an internal address (loopback, link-local and so on) outside `10.0.0.0/8`,
    `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10` and `fc00::/7`, or on a cloud's metadata, DNS or time address:
    give the service an address in one of those ranges. A listed host on a public address works as before;
  - a host in that list on the address of Pulse's Postgres or Redis, whatever the port: give the service an address of its
    own;
  - with an empty list too, the very host named in `POSTGRES_HOST`, `PULSE_REDIS_URL` or `CELERY_BROKER_URL`, on a public
    address: use another name for the site.

  An entry written with a final dot (`erp.internal.acme.test.`) did nothing in v0.2.0 and now opens its host: take it out
  if it should stay refused.

  The new list `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` opens the same addresses. To see what each listed host and the
  hosts of those three settings resolve to, on the Pulse host, before the checkout moves to v0.3.0 (the last word is the
  name; reads only):

  ```bash
  docker compose -f compose.yaml -f compose.release.yaml exec worker getent --no-addrconfig ahosts erp.internal.acme.test
  ```
- **A name with `ß`, a final `ς` or a joiner is checked at its own domain.** v0.2.0 looked `straße.example` up as
  `strasse.example`, and checked that site. The result of such a monitor can change at the upgrade.
- **A check reads at most 1 MiB of an answer, decompressed** ([ADR 0010](../adr/0010-check-deadline.md)). A
  monitor with `assertions` whose body is longer fails with `assertion_failed` and opens an incident as any
  failure does. One without `assertions` on a page over 1 MiB is judged once its first MiB has come, so one that
  was a `timeout` because the whole page came too late can now pass.
- **A request's body takes at most 64 KiB** ([ADR 0028](../adr/0028-api-documentation.md)): over it, `413`. v0.2.0 took
  2.5 MB. Only a monitor's very long `assertions` came near, and those have a limit of their own, next.
- **A request's body is read as UTF-8 only** (the same ADR). One whose `Content-Type` names another charset, such as
  `application/json; charset=iso-8859-1`, is now a `400`: send UTF-8, and `charset=utf-8` or no charset. One nested
  more than 100 levels deep is a `400` too; Pulse's deepest has 3.
- **The schema's `400` of an operation that takes a body is `BadRequest`** (the same ADR): messages per field, or
  `{"detail": "<message>"}` when the body could not be read. Pulse always answered both; the schema had only the first.
  Generate your client again, and read both.
- **`assertions` take at most 2,048 bytes** ([ADR 0023](../adr/0023-json-assertions.md)), all keys and values together, as
  the API answers them (compact JSON in UTF-8); v0.2.0 had no limit but 20 keys. Creating a monitor with more, or sending
  more in a `PATCH`, is now a 400. A monitor stored with more keeps them, is checked as before, and any other field can be
  changed: shorten them before a script sends them again. On the Pulse host, after the upgrade, this lists the monitors
  concerned, deleted ones that can still be restored included: the organization, the monitor's id, its bytes and its name,
  one line each (nothing printed: there are none):

  ```bash
  deploy/release compose exec -T api python manage.py shell -v 0 <<'EOF'
  from django.db.models import F, Func, IntegerField
  from rest_framework.renderers import JSONRenderer
  from monitors.models import Monitor
  from orgs.models import Organization

  size = Func(F("assertions"), function="octet_length", template="%(function)s(%(expressions)s::text)", output_field=IntegerField())
  for organization in Organization.objects.any_state().filter(purged_at=None).order_by("id"):
      with organization:
          # An answer writes some characters in twice the bytes Postgres counts.
          longer = Monitor.all_objects.annotate(size=size).filter(size__gt=1024).order_by("id")
          for monitor in longer.iterator(chunk_size=1):
              answered = len(JSONRenderer().render(monitor.assertions))
              if answered > 2048:
                  print(organization.slug, monitor.pk, answered, ascii(monitor.name))

  EOF
  ```

### Webhook receivers

**A receiver written for v0.2.0 refuses everything v0.3.0 sends: the signature is new, and so is the secret**
([ADR 0074](../adr/0074-standard-webhooks.md)). The old signature goes without notice: a v0.2.0 receiver needs
the new secret at this upgrade in any case. Read these notes before each later upgrade too: until 1.0.0 they are where a
change that breaks a receiver is announced; from 1.0.0 on it is announced at least 90 days and one release before
([README → Receiving alerts](../../README.md#receiving-alerts), _What may change_). Whoever runs a receiver makes these
changes; the first two steps come before the upgrade. An installation built from untagged `main` follows
[its own steps](#an-installation-built-from-untagged-main) instead.

1. **Before: teach it the new requests, and keep the old check.** A request with a `webhook-signature` header is
   v0.3.0's: check it with the new secret only. One without is v0.2.0's: check it with `PULSE_WEBHOOK_SECRET` only.
   [The signature](#the-signature) has both in one function, and the id by which to drop repeats of each. The other
   changes to accept are listed below. A firewall in front of it that matches v0.2.0's `User-Agent` needs the new one
   too.
2. **Before, if it is on a private address:** the operator adds its host to `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`
   in `.env`. v0.2.0 called any address; without the entry v0.3.0 refuses to make the destination (400). The list is one
   for the whole installation: an owner or admin of any organization can then send to that host. Never put `api`,
   `postgres` or `redis` on it ([CONFIGURATION.md](../CONFIGURATION.md)).
3. **Right after: an owner or admin makes the destination.** An incident that opens before that is announced to nobody,
   then or later. Their second factor must be set up first ([README → Quick start](../../README.md#quick-start), step
   8). From any machine with `curl` and `python3`, log in with the password and a code:

   ```bash
   PULSE=https://pulse.example.com
   CHALLENGE=$(curl -s -X POST $PULSE/login -H 'Content-Type: application/json' \
     -d '{"email": "you@example.com", "password": "<your password>"}' \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["challenge"])')
   CODE=<the 6 digits the app shows>
   TOKEN=$(curl -s -X POST $PULSE/login/mfa -H 'Content-Type: application/json' \
     -d "{\"challenge\": \"$CHALLENGE\", \"code\": \"$CODE\"}" \
     | python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
   ```

   Within 5 minutes of that login (later the answer is 403 `reauth_required`: log in again), with your organization's
   slug for `acme` and the receiver's URL:

   ```bash
   curl -s -X POST $PULSE/t/acme/destinations/ -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"name": "Alert receiver", "type": "webhook", "url": "https://hooks.example.com/pulse/acme"}' \
     | python3 -m json.tool
   ```

   The answer holds the destination's `id` and its `secret`, this once: store the secret in the receiver at once. An
   alert sent before the receiver has it is refused with 401 and sent again for 30 minutes
   (`PULSE_DELIVERY_RETRY_MINUTES`). A receiver that several organizations share gets one secret from each: give each
   destination a URL of its own, so the receiver knows which secret to check with. Beside the secret, store the
   organization's id, `organization_id` in the answer of
   `curl -s $PULSE/t/acme/ -H "Authorization: Bearer $TOKEN"`: a request signed with one organization's secret may only
   speak of that organization. Undo: the same `curl` with
   `-X DELETE` on `$PULSE/t/acme/destinations/<id>/` and no `-d`.
4. **After: test it**, with the `id` of step 3 for `<id>`:

   ```bash
   curl -i -X POST $PULSE/t/acme/destinations/<id>/ping/ -H "Authorization: Bearer $TOKEN"
   ```

   It answers `202`, and the receiver gets a `ping`. Making the destination already sent one, which the receiver refused
   if it did not have the secret yet: `health` in `GET /t/acme/destinations/<id>/` then says `failing` until this one is
   taken. Nothing to undo.
5. **Once you will not roll back:** remove the old check and the old secret. Until then a captured v0.2.0 request still
   passes the check, and only the ids the receiver remembers stop it. After a rollback v0.2.0 signs with
   `PULSE_WEBHOOK_SECRET` again.

What changed in a request:

| | v0.2.0 | v0.3.0 |
| --- | --- | --- |
| Sent to | `PULSE_WEBHOOK_URL`, for every organization | each webhook destination of the organization |
| Signed with | `PULSE_WEBHOOK_SECRET` | the destination's own secret |
| Signature | `X-Pulse-Signature`, over the body | `webhook-signature`, over the id, the time and the body ([The signature](#the-signature)) |
| `webhook-id` header | none: drop a repeat by `organization_id` and `alert_id` | the delivery's id, the same on every attempt: drop a repeat by it |
| `webhook-timestamp` header | none | when this attempt was sent, unix seconds |
| `User-Agent` header | `python-httpx/<version>` | `Pulse-Webhook`: to filter by, no proof of anything |
| `event` | `incident.opened`, `incident.resolved` | also `incident.closed` (the monitor was deleted: end the alert as for `incident.resolved`; `downtime_seconds` is null) and `ping` (a test: answer 2xx and do nothing) |
| Fields of every event | | `version`, `event_id`, `occurred_at`, `delivery_id` and `attempt` are new |
| Fields of an incident's event | | three more, `closed_reason`, `incident_state` and `fallback`; none is gone or renamed |
| An `incident.opened` sent again after the incident ended | `resolved_at` and `downtime_seconds` were filled in | both stay null; `incident_state` says `resolved` or `closed` |
| Fields of a `ping` | | those of every event, `organization_id`, `organization`, `destination_id` and `sent_at`: no monitor and no incident |
| Answers 400, 405, 410, 413, 415, 422 and redirects | sent again, 5 attempts in all | final: never sent again by itself. Answer 503 for "not now" |
| Other answers than 2xx, or none in time | 5 attempts in all | sent again for 30 minutes (`PULSE_DELIVERY_RETRY_MINUTES`) |

Accept fields and `event` values you do not know: more may be added. Every field:
[README → Alerts](../../README.md#alerts).

#### The signature

v0.3.0 signs as [Standard Webhooks](https://www.standardwebhooks.com/) says, so a library of that name checks it, with
the destination's `secret` as answered. In Python (`pip install standardwebhooks`), a receiver that takes both
releases during the upgrade:

```python
import hashlib
import hmac
import json

from standardwebhooks import Webhook


def received(headers, raw_body, old_secret, new_secret, organization_id):
    """The alert and the id to drop its repeats by; an exception for a request to refuse
    with 401. No new secret yet: None. `organization_id`: whose secret the new one is."""
    if "webhook-signature" in headers:
        if not new_secret:
            raise ValueError("no secret yet")
        alert = Webhook(new_secret).verify(raw_body, dict(headers))
        if alert["organization_id"] != organization_id:
            raise ValueError("another organization's alert")
        return alert, headers["webhook-id"]
    if not old_secret:
        raise ValueError("no old secret")
    expected = hmac.new(old_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    given = headers.get("X-Pulse-Signature", "")
    if not hmac.compare_digest(expected.encode(), given.encode()):
        raise ValueError("bad signature")
    alert = json.loads(raw_body)
    # Only the body is signed here: never take the id from a header.
    if "alert_id" not in alert:  # a test, which v0.2.0 never sends
        return alert, alert["delivery_id"]
    return alert, f"{alert['organization_id']}/{alert['alert_id']}"
```

`headers` ignores the case of names, as every web framework's do; `raw_body` is the bytes received, before any parsing.
The organization is compared for the new requests only: v0.2.0 signs every organization's alerts with one secret, so
its signature cannot say whose alert it is.
An alert the old release sent and the new one sends again, because no 2xx came back before the upgrade, has another id
the second time: the receiver takes both. For another language, or without the
library: [README → Receiving alerts](../../README.md#receiving-alerts).

#### An installation built from untagged `main`

It already has destinations. They stay, with their secrets, but the old check there uses the destination's secret, and
the libraries misread how that secret is written. The receiver needs **two** spellings of it:

1. **Before:** keep the secret as it was given, for the old check: that check uses its text as it is, `whsec_` included.
   The new check needs the same secret in standard base64: after `whsec_`, every `-` becomes `+` and every `_` becomes
   `/`, and `=` goes at the end. Store the organization's id beside it, as step 3 above says. With `received` from
   above, this takes both releases:

   ```python
   def in_standard_base64(secret):
       text = secret.removeprefix("whsec_").rstrip("=")
       return "whsec_" + text.replace("-", "+").replace("_", "/") + "="


   def received_from_main(headers, raw_body, secret, organization_id):
       alert, repeat_id = received(
           headers, raw_body, secret, in_standard_base64(secret), organization_id
       )
       if alert["organization_id"] != organization_id:
           raise ValueError("another organization's alert")
       return alert, repeat_id
   ```

   It compares the organization for the old requests too: on `main` each destination has its own secret, so whoever
   holds one organization's could otherwise sign an alert that names another. The old requests of `main` have a
   `webhook-id` too, but their signature does not cover it: `received` takes the id from the body. A destination made
   after the upgrade needs nothing else: its secret comes out of the rewriting as it was.
2. **After:** test it, `POST /t/<slug>/destinations/<id>/ping/`.
3. **Once you will not roll back:** remove the old check, and store the secret in standard base64 only.

### Deployment

- **The checkout is the tag**: `git checkout v0.3.0`, as [DEPLOY.md → Running one](../DEPLOY.md#running-one)
  step 1 says. Its Compose files and `Makefile` start two new services beside `api`, `worker` and `beat`:
  `deliveries`, which sends alerts to destinations, and `scheduler`, which runs beat's tick on a queue of its
  own ([ADR 0058](../adr/0058-readiness-and-pipeline-health.md)).
- **`backup` runs the published `pulse-backup` image**, no longer one built from the checkout. `make up` pulls
  it and recreates `backup`; the `backups` volume, with every dump, is kept. `PULSE_BACKUP_VERSION` is set only
  after a rollback to v0.2.0, which published no `pulse-backup`
  ([DEPLOY.md → Rolling back](../DEPLOY.md#rolling-back)).
- **`postgres` and `redis` restart once, at `make preflight`** (at `make up` if you skip it): both have a new image,
  the same versions with Debian's security fixes, and a log limit; `redis` also gets a memory limit and `postgres`
  256 MB of shared memory, taken from the host only as it fills
  ([DEBUGGING.md → Postgres's shared memory fills up](../../DEBUGGING.md#postgress-shared-memory-fills-up)). Their
  volumes are kept. v0.2.0 is still the version that runs, and for those seconds (4 on a small database; a large or busy one can take longer to
  stop):
  - some API requests and status pages answer 500, and `/ready` 503;
  - a check it was running or had queued may be lost. Nothing is recorded for it, and the monitor is next checked one
    interval later: up to a day later for the longest interval;
  - an alert it was sending may be lost: v0.2.0 does not send it again;
  - its worker reconnects, or exits and is started again by Docker.

  Run it at a quiet moment, and not while a backup's dump runs (below). With 20 million checks (4.4 GB), Postgres took
  no writes for 1 to 2 s of it. If you go back before `make up`, by undoing DEPLOY.md's steps 2 and 1, both restart
  once more, on the old images. [Rolling back](../DEPLOY.md#rolling-back) after `make up` keeps the new images.
- **Every container but Postgres has a memory limit**, the defaults above. A container that reaches its limit
  is killed and restarted.
- **The host runs only the images whose digests the release published.** Every `make` target that starts,
  runs or migrates the release's containers checks `pulse` and `pulse-backup` against this release's `release-images.txt` and
  the registry's tags first, and stops with `not upgrading; nothing was started or migrated` when they differ
  ([DEPLOY.md → Running one](../DEPLOY.md#running-one), step 3, `make verify-release`). The host needs `curl`,
  and the checkout's `origin` must be the GitHub repository the releases are published in, as
  `https://github.com/<owner>/pulse` or `git@github.com:<owner>/pulse.git` (`git remote get-url origin`). `make loadtest-up` and
  `make loadtest-seed`, which run an `api` built from the checkout, refuse on a release host.
  A Compose command typed by hand, or in a script of yours, is `deploy/release compose …` in place of
  `docker compose -f compose.yaml -f compose.release.yaml …`, which now refuses to start
  (`required variable PULSE_IMAGE is missing a value`).

### Database and migration

- **Postgres's log no longer keeps refused statements.** v0.2.0's did, so it can hold password hashes and monitors'
  URLs. `make preflight` (or `make up`, if you skip it) recreates the `postgres` container (its data stays), which
  deletes the old log where Docker keeps it itself, as it does by default. Where logs are sent to another store, delete the old `postgres` lines there. On a
  managed Postgres, set the parameters yourself
  ([OPERATIONS.md → Postgres's own log](../OPERATIONS.md#postgress-own-log)).
- **No planned stop**: every migration since v0.2.0 works with v0.2.0 running, which CI's `compat` job proves. While
  `make up` replaces the containers, and again on a rollback:
  - requests to the API and the status pages fail for about 5 s, and for up to 30 s more while a slow request finishes:
    the old `api` answers what it is working on and takes nothing new. In the same small trial as below: 4 to 6 s with no
    slow request, 27 to 28 s with one "check now" of 25 s under way;
  - **checks pause**: the old `worker` finishes the checks it is running and starts no other, so the pause lasts as long
    as the slowest of them, up to 80 s, and the new container's start. A check still waiting when its monitor's interval
    is over is not made, so monitors with a short interval miss some. In a small trial, monitors checked every 10 s waited
    17 to 20 s between two checks when no check was slow, and 34 to 36 s when two took 20 s.

  The migrations before it stop nothing. Measured on a development machine with 20 organizations, one of them with
  1,000 monitors checked every 30 s (20 million checks, 4.4 GB): they took 29 to 52 s, and storing a check or answering
  a request waited for them up to 0.2 s, or 2.5 s while other work kept the disk busy.
- **Type neither `make preflight` nor `make up` while a backup's dump runs.** `make preflight` restarts Postgres, which
  ends the dump: `backup` logs `dump failed:` and tries again 15 minutes later. At `make up` the dump holds every table:
  `migrate_all` gives up after 5 s, during which requests wait too, with `a lock was not granted within 5000 ms`, and
  `make up` stops before it replaces anything. Dumps start at 02:00 UTC and then every `PULSE_BACKUP_INTERVAL_HOURS` (24
  if not set), 15 minutes after one that failed, and at once when the `backup` container starts and its last dump failed
  or is older than that interval. So take one yourself first, on the host, in Pulse's checkout, before
  `git checkout v0.3.0`, and not in the last minutes before a start time:

  ```bash
  make backup
  ```

  It waits for a dump that is running, writes a new one (25 s for those 4.4 GB) and prints `dump <file> written`: then
  none runs, and there is a dump from just before the upgrade to go back to. Undo: none needed, the dump is deleted with
  the others after `PULSE_BACKUP_KEEP_DAYS`. `make logs SERVICE=backup` shows the scheduled dumps only, each with a line
  when it is over (Ctrl+C leaves the log). If `make up` stopped, type it again once the dump is written.
- **Set `PULSE_LOW_COVERAGE_PERCENT` before the upgrade** if 90 is not what you want, and do not change it until the
  past days are stored: 31 a run, so up to 13 hourly runs for 400 days. Each run uses the value it finds, and a stored
  day keeps it for good ([ADR 0065](../adr/0065-reports-by-time.md), part 4). All are stored once the worker's
  hourly `rolled up` line says `0 monitor days`, with no `roll_up_checks skipped` line in the same run:
  `docker compose logs worker | grep -E "rolled up|roll_up_checks skipped"` shows both
  ([OPERATIONS.md → Data retention](../OPERATIONS.md#data-retention)).
- **The first hourly runs after the upgrade take longer.** The first three store the time v0.2.0's hourly sums stand for
  ([ADR 0065](../adr/0065-reports-by-time.md)), and each stores 31 past days: 28 to 41 s a run for 1,190 monitors, where
  a later one takes 3 s, and 75 to 150 s for 1,000 with 1 GB of memory for Postgres. Until then each read estimates that
  time itself, the same way, so no figure changes when they run, but two things wait for them:
  - the reports (`/t/<slug>/reliability/`) answer 503, `Some days of this period are not stored yet`, until the days of
    their period are stored, the oldest first: after four runs where the monitors were 100 days old, 13 for 400 days;
  - the public status page is slow to compute. On a development machine, with 91 days of checks every 30 s:

    | Public monitors, memory of Postgres | v0.2.0 | Before the runs | After them |
    | --- | --- | --- | --- |
    | 200, 1 GB | 0.5 s | 5 s | 0.2 s |
    | 1,000, 1 GB | 3 s | 43 to 50 s, up to 150 s on a busy machine | 0.8 s |
    | 1,000, 4 GB | 1.5 s | 15 to 21 s | 0.8 s |

    Each computation holds one of the `WEB_CONCURRENCY` (2) `api` processes, and gunicorn kills one after 60 s: with
    about 1,000 public monitors on a small Postgres the page may not answer at all until the days are stored.

  By itself the job runs once an hour. To have it done at once, on the Pulse host, in the checkout, after `make up`:

  ```bash
  for run in $(seq 14); do
    out=$(deploy/release compose exec -T worker python manage.py shell -v 0 -c "from monitors.tasks import roll_up_checks; roll_up_checks()" 2>&1) &&
      grep -oE 'rolled up [^"]*|roll_up_checks skipped [^"]*' <<< "$out" || { echo "$out"; echo "Pass $run failed: the error is above."; break; }
    case "$out" in *"roll_up_checks skipped"*) ;; *"and 0 monitor days"*) echo "All days are stored."; break ;; esac
  done
  ```

  Each pass prints its `rolled up` line, here and not in the worker's log. It ends with `All days are stored.` (after about
  2 minutes for 1,190 monitors, 100 days old; 4 to 8 for 1,000 with 1 GB for Postgres), or after 14 passes: type it again if
  the last line does not say so. If a pass fails, for one organization or for all, it shows the error and stops; what the
  others stored stays. Repair the cause and type it again: it is safe to repeat. Nothing to undo.

  `check_hours` roughly doubles on disk and does not shrink (680 MB to 1.4 GB for those 1,190 monitors, the whole
  database 4.4 to 5.2 GB); later rows reuse the space. After a rollback and a second upgrade, the first run also sums up again the
  hours v0.2.0 did (6 s for two days of 500 monitors): measured, their figures can then move a little.
- **Rolling back to v0.2.0 keeps the new tables and columns**, and v0.2.0 ignores them. What v0.2.0 then does
  with soft-deleted monitors, deleted organizations, emptied destinations and slug holds, and why none of those
  migrations is unapplied, is in [README → Rolling back](../../README.md#rolling-back). It also takes protections away:
  read the next section before you decide to.
- **Whoever was removed, left or was deactivated stays out under v0.2.0**, after a rollback and for the moments both
  releases run during an upgrade: their membership no longer names their account
  ([ADR 0014](../adr/0014-ownership.md)). v0.2.0 cannot remove anyone else. To take someone out while it runs, the
  owner makes an admin a member, who still reads, until v0.3.0 runs again.
- **`make restore-tenant` refuses a dump made before the upgrade**: its shared tables
  differ. `make restore` takes it whole.

### After upgrading: who is not alerted yet

After [DEPLOY.md → Running one](../DEPLOY.md#running-one), step 8, on the Pulse host, in the checkout Pulse runs from:

```bash
make without-destination
```

It lists each organization with no active destination, by slug and public id, then their number:

```text
acme 0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07: no destination
globex 7d3f1a52-8c0e-4b6d-a1f4-5e9b2c7d6a18: 1 inactive
2 of 3 organizations have no active destination
```

Right after the upgrade that is every organization. Tell the owner of each one listed to make a destination
([README → Alert destinations](../../README.md#alert-destinations)), and run it again until it ends `0 of`. It reads
only: nothing to undo. An organization that `could not be read` is named too, and the command then fails: the list is
incomplete, and the log above it says why. Until each has one:

- each incident that opens there is one WARNING in the log of `worker`, `alert_not_routed`, with the ids of the
  alert, the incident and the monitor;
- everyone in the organization sees `no_active_destination` under `warnings` in `GET /t/<slug>/`.

### Rolling back to v0.2.0 takes protections away

v0.2.0 knows nothing of what was added since, and `.env` cannot turn it on there, but for the allowed hosts of step 1. The
first five rows were tried on v0.2.0's image after a real upgrade and rollback (the third with Azure's address, and with
listed hosts on loopback and on Pulse's Postgres); of the last, only the token was seen, the rest is read in its code.

| Back on v0.2.0 | What it means |
| --- | --- |
| **Sign-up is open** | `PULSE_SIGNUP=closed` is not read: whoever reaches `POST /signup` gets an account and an organization, whose monitors make Pulse send requests |
| **No second factor** | a password alone logs in an owner or admin who set one up, and changes everything: it invited an admin and made an API key. So does a session they opened before setting it up |
| **More addresses are checked** | existing monitors there are checked again, and new ones accepted, on any Pulse host: the hosts listed above under "An allowed private host opens private addresses only", and `fec0::/10` and the cloud services under "More addresses are refused", which matter where Pulse runs inside one of those clouds |
| **A deleted organization is back** | its members, its API keys and its public status page work again, and so do its checks. A deleted public monitor is on the status page again, but not checked |
| **"Check now" can stop the API** | two at once on slow targets held every other request for 24 s |
| No audit log | nothing done meanwhile is in it, then or later |
| Less is bounded or removed | a check reads an answer of any size, a slow DNS lookup holds the API, an invitation's token is shown to whoever makes it even with mail on, and nothing deleted is purged |

What was ended stays ended: a session logged out, an API key revoked and a person removed or deactivated by the new version were
refused by v0.2.0 too.

v0.2.0 cannot refuse any of this itself, so what stands in front of Pulse on your host, your proxy below, must
([DEPLOY.md → What must stand in front of Pulse](../DEPLOY.md#what-must-stand-in-front-of-pulse)), **before** v0.2.0 can be
reached. It answers `403` to every address **except** those that begin with one of these:

| Passed on | For |
| --- | --- |
| `/health`, `/ready` | your checks and alarms |
| `/token/refresh`, `/reauth`, `/logout`, `/me/`, `/invites/accept` | people who already have an account |
| `/t/<slug>/`, its last slash included, for each organization that is not deleted (step 2 lists them) | members, API keys and status pages |
| `/login`, unless a password alone is not enough for you | new logins, yours included |
| `/signup`, only if anyone may sign up | new accounts, invited people's too; each new organization's `/t/<slug>/` is then yours to add |

Do not turn it round and refuse `/signup` and the others by name: Pulse decodes an address (`%73` is `s`, `%2F` is `/`), your
proxy may compare it in another form, and the spelling it does not recognise gets through (seen twice on HAProxy). Here
such a spelling is refused.

If your proxy cannot do that, or the check does not print what it should, stop public access before the
rollback instead: take Pulse's host name off the proxy, or let only your own addresses through, until the new version runs
again. Checks and alerts go on meanwhile; nobody else reaches the API or a status page. From a machine that is not let
through, `curl --silent --output /dev/null --write-out '%{http_code}\n' --max-time 5 https://pulse.example.com/health` prints
anything but `200`; on the host, `curl --silent --output /dev/null --write-out '%{http_code}\n' http://localhost:8100/health`
still prints `200`. If you can do neither, stay on the new version and correct the fault there.

Type the steps on the Pulse host, in the checkout, **before** DEPLOY.md's _Rolling back_, step 1. Keep the order: step 1
needs the logins and the deleted organizations that step 2 may refuse.

1. List what v0.2.0 would check and the new version refuses: first the hosts of `PULSE_ALLOWED_PRIVATE_HOSTS`, whether or not
   a monitor uses them, then the monitors, those of deleted organizations included. A line is `listed`, `refused` or
   `not judged`, the host and, for a monitor, the organization, `active` or `deleted`, its public id, the monitor's id and its
   name (nothing printed: there are none). It looks the hosts up and changes nothing:

   ```bash
   deploy/release compose exec -T api python manage.py shell -v 0 <<'EOF'
   import ipaddress
   import httpx
   from django.conf import settings
   from core import ssrf
   from monitors.models import Monitor
   from orgs.models import Organization

   allowed = frozenset(settings.PULSE_ALLOWED_PRIVATE_HOSTS)
   opened = {name.lower() for name in allowed}

   def refused_by_v020(address):
       ip = ipaddress.ip_address(address)
       return ip.is_private or ip.is_reserved or ip.is_multicast or not ip.is_global

   def verdict(url):
       try:
           ssrf.safe_address(url, allowed_private_hosts=allowed)
           return None
       except httpx.InvalidURL:
           return None  # v0.2.0 cannot call it either
       except OSError:
           return "not judged"
       except ssrf.BlockedAddress:
           target = httpx.URL(url)
       try:
           addresses = ssrf.resolve(target.host, target.port or ssrf.DEFAULT_PORTS[target.scheme])
       except OSError:
           return "not judged"
       if not any(refused_by_v020(address) for address in addresses):
           return "refused"
       return "listed" if target.host.lower().rstrip(".") in opened else None

   for name in sorted(allowed):
       found = verdict(f"http://[{name}]/" if ":" in name else f"http://{name}/")
       if found in ("listed", "not judged"):
           print(found, ascii(name), "in PULSE_ALLOWED_PRIVATE_HOSTS")
   for organization in Organization.objects.any_state().filter(purged_at=None).order_by("id"):
       state = "deleted" if organization.deleted_at else "active"
       with organization:
           for monitor in Monitor.objects.order_by("id"):
               if found := verdict(monitor.url):
                   print(found, ascii(httpx.URL(monitor.url).host), organization.slug, state, organization.public_id, monitor.pk, ascii(monitor.name))

   EOF
   ```

   `not judged`: the host does not resolve now, and v0.2.0 calls whatever address it gets once it does. Type the list again. If
   it stays so, take a host of the setting out like a `listed` one and have the monitor deleted like a `refused` one, or accept
   that. If every line is, the lookups of `api` fail: repair them first.

   `listed`: only `PULSE_ALLOWED_PRIVATE_HOSTS` opens the host on v0.2.0, to new monitors too. Take it out of the setting, which
   nobody notices, since the new version refuses it already. The first command prints the line, to keep; in the second, type the hosts that stay,
   separated by commas (none: nothing after the `=`):

   ```bash
   grep '^PULSE_ALLOWED_PRIVATE_HOSTS=' .env
   sed -i 's/^PULSE_ALLOWED_PRIVATE_HOSTS=.*/PULSE_ALLOWED_PRIVATE_HOSTS=erp.internal.acme.test/' .env
   ```

   v0.2.0 reads it when _Rolling back_, step 3, starts it, and then refuses the monitors there (`blocked`) and new ones (400).
   Check it after that step: `deploy/release compose exec api printenv PULSE_ALLOWED_PRIVATE_HOSTS` prints the hosts that
   stay. Undo: the same `sed` with the hosts of the kept line, then `make up`.

   `refused`: v0.2.0 checks it whatever `.env` says. Have the organization delete it while the new version still runs:
   v0.2.0 does not check a monitor deleted before the rollback. Do not delete it again there, which erases it, nor change its
   interval, which checks it again. Undo: restore it after step 3, within `PULSE_GRACE_DAYS`.

   In a deleted organization nobody can delete a `refused` monitor, and v0.2.0 checks it again. Its owner restores the organization
   (`POST /me/organizations/<slug>/restore`), deletes the monitor and deletes the organization again, which starts its
   `PULSE_GRACE_DAYS` anew; its checks and alerts run in between. If the owner cannot be reached, either accept that the address
   is checked, or stay on the new version. One past its `purge_after` cannot be restored: `make purge` erases it, for good.
2. List the organizations to pass on. It prints `/t/` alone when none is deleted, and else a line for each that is not. It
   changes nothing:

   ```bash
   deploy/release compose exec -T api python manage.py shell -v 0 <<'EOF'
   from orgs.models import Organization

   if Organization.objects.any_state().filter(deleted_at__isnull=False, purged_at=None).exists():
       for organization in Organization.objects.active().order_by("slug"):
           print(f"/t/{organization.slug}/")
   else:
       print("/t/")

   EOF
   ```

   Have your proxy pass on these and the addresses of the table above, and refuse the rest. Then, with your host name, and a deleted
   organization's slug in place of `globex` (leave its two addresses out if there is none), from any machine:

   ```bash
   for address in /no-such-address /signup /%73ignup /t/globex/status /t%2Fglobex/status /health /health/../signup; do curl --silent --path-as-is --output /dev/null --write-out '%{http_code} ' "https://pulse.example.com$address"; done; echo
   ```

   prints `403 403 403 403 403 200`, then `403` or `404`. `404` for the first: your proxy still passes on what it does not know.
   `405` is Pulse's answer to `/signup`, right only if you pass that on; for the last alone, your proxy tidies the address after
   judging it, and must do so before. If `/login` is not in your list, look that it answers `403` too.

   Whoever is logged in stays so, for up to 30 days after their login, and API keys work: this does not stop a session opened
   before its owner set up the second factor. A deleted organization's checks still run and its alerts still go out.
   Undo: step 3.

   Then roll back (DEPLOY.md, _Rolling back_), and type the check once more when v0.2.0 runs.
3. When the new version runs again (its `make up` has ended), and not before, take the rules of step 2 away, or give public
   access back. `/signup` in the check of step 2 then prints `405`. The sessions v0.2.0 opened must give a code again. What was made
   there stays, so have each organization look through its API keys, invitations and members, and look for new organizations
   in `make releases`. A deleted organization is refused again by itself; what was made in it is there if its owner restores
   it.

## Deprecated

None. Nothing in v0.2.0's API was deprecated, given a sunset or removed in this release: the changes a client
may notice, the invite answer's `token` and a "check now" that records nothing, are listed above.

**The promise of notice now starts with 1.0.0.** v0.2.0 promised at least 90 days before anything is removed from the
API, whatever the version. Every release before 1.0.0 is now a beta, which may break the API or the webhooks without
that notice. Before each upgrade, whoever keeps a client or a webhook receiver reads that release's upgrade notes: they
say what to change ([README → Compatibility](../../README.md#compatibility)).
