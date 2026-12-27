# Upgrading from v0.2.0

## Before upgrading: breaking changes and required actions

**One new required variable, `PULSE_SECRETS_KEY`, and two to remove; alerts no longer go to `PULSE_WEBHOOK_URL`;
the API is not backward-compatible with v0.2.0 for an installation that sends mail. No planned stop: migrate
first, then the new code ([DEPLOY.md → Running one](../DEPLOY.md#running-one)). A rollback gives people removed
since the upgrade their access back.**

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
  `PULSE_SCHEDULER_MEMORY`, `PULSE_BEAT_MEMORY`, `PULSE_REDIS_MEMORY`, `PULSE_BACKUP_MEMORY` and
  `PULSE_PROXY_MEMORY`, `PULSE_WORKER_CONCURRENCY`, and the optional TLS proxy's `PULSE_DOMAIN`,
  `PULSE_PROXY_TLS` and ports (off unless `COMPOSE_PROFILES=proxy`).
- **Check that your own proxy waits for slow clients.** One that passes a request on before its body has arrived,
  or an answer only as fast as its client reads, lets a few such clients stop the API, v0.2.0's too. nginx is right by
  default; what any proxy must do: [DEPLOY.md → TLS in front of Pulse](../DEPLOY.md#tls-in-front-of-pulse). The shipped
  proxy does it.
- **The shipped proxy refuses a body over 64 KiB itself**, with the `413` the API now gives too
  ([below](#application-and-api)); and its own errors are JSON. It speaks HTTP/1.1 only: browsers and usual clients follow by themselves, a client
  set to HTTP/2 only fails.
- **`PULSE_PROXY_MEMORY` is now `384m`** by default, `128m` before; an existing `.env` keeps its own value: change it. It is
  a limit, not a reservation (about 53 MB in ordinary use). Limit the connections of one address in the firewall in front
  of the proxy: the command is in [DEPLOY.md → Limiting connections](../DEPLOY.md#limiting-connections).
- **A status page over 2 MB can be a 429**, with `Retry-After` and `limit` `large_answers_at_once`, while Pulse is busy
  with another request that waits, of any organization: another such page still being read, a "check now", a slow lookup or
  a long reliability report. It takes about 2,300 public monitors with three incidents each, or 8,800 with none.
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
  [After upgrading](#after-upgrading-who-is-not-alerted-yet) lists the organizations without one; what a webhook
  receiver must change is in [Webhook receivers](#webhook-receivers). An alert v0.2.0 made and had not sent yet goes
  to the destinations the organization has when the new version picks it up. An incident open across the upgrade gets
  no ending: its opening went to the old receiver, and no destination was told. An organization's deliveries make at
  most 600 attempts an hour, retries included; past that an alert waits for its turn, late and not given up. Undo: the
  previous version, whose alerts go to `PULSE_WEBHOOK_URL` again; deliveries still pending wait until the next upgrade.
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
  them one after another. `WEB_CONCURRENCY` must now be from 1 to 50, or Pulse
  does not start (`pulse.E046`).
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

**A receiver written for v0.2.0 refuses everything v0.3.0 sends until it has a new secret.** Whoever runs one makes
these changes; the first two steps come before the upgrade.

1. **Before: teach it the new requests, and keep the old check.** A request with an `X-Pulse-Timestamp` header is v0.3.0's:
   check it with the new secret only. One without is v0.2.0's: check it with `PULSE_WEBHOOK_SECRET` only.
   [The signature](#the-signature) has both in one function, and what to drop repeats by. The other changes to accept
   are listed below.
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
5. **Once you will not roll back:** remove the old check and the old secret. After a rollback v0.2.0 signs with
   `PULSE_WEBHOOK_SECRET` again.

What changed in a request:

| | v0.2.0 | v0.3.0 |
| --- | --- | --- |
| Sent to | `PULSE_WEBHOOK_URL`, for every organization | each webhook destination of the organization |
| Signed with | `PULSE_WEBHOOK_SECRET` | the destination's own secret |
| What is signed | the body: `X-Pulse-Signature: <hex>` | the time and the body: `X-Pulse-Signature: v1=<hex>`, over the new header `X-Pulse-Timestamp`, a dot and the body ([The signature](#the-signature)) |
| Drop a repeat by | `organization_id` and `alert_id` | the body's `delivery_id`, the same on every attempt; the new `webhook-id` header says it too, unsigned |
| `event` | `incident.opened`, `incident.resolved` | also `incident.closed` (the monitor was deleted: end the alert as for `incident.resolved`; `downtime_seconds` is null) and `ping` (a test: answer 2xx and do nothing) |
| Fields of an incident's event | | more: `version` (1), `event_id`, `occurred_at`, `delivery_id`, `attempt`, `fallback`, `closed_reason` and `incident_state`; none is gone or renamed |
| An `incident.opened` sent again after the incident ended | `resolved_at` and `downtime_seconds` were filled in | both stay null; `incident_state` says `resolved` or `closed` |
| Fields of a `ping` | | `version`, `event`, `delivery_id`, `organization_id`, `organization`, `destination_id`, `sent_at`: no monitor and no incident |
| Answers 400, 405, 410, 413, 415, 422 and redirects | sent again, 5 attempts in all | final: never sent again by itself. Answer 503 for "not now" |
| Other answers than 2xx, or none in time | 5 attempts in all | sent again for 30 minutes (`PULSE_DELIVERY_RETRY_MINUTES`) |

Accept fields and `event` values you do not know: more may be added. Every field:
[README → Alerts](../../README.md#alerts).

#### The signature

The HMAC-SHA256 is now of `X-Pulse-Timestamp`, a dot and the raw body, and a request more than 5 minutes old is refused,
so a captured one cannot be sent again later. The key is the destination's whole `secret` as answered, `whsec_` included:
do not decode it. Why, and every id: [README → Receiving alerts](../../README.md#receiving-alerts). In Python, a receiver
that takes both releases during the upgrade:

```python
import hashlib
import hmac
import json
import time

WINDOW_S = 300


def received(headers, raw_body, old_secret, new_secret, organization_id):
    """The alert and the id to drop its repeats by; an exception for a request to refuse
    with 401. A secret you do not have: None. `organization_id`: whose secret the new
    one is."""
    timestamp = headers.get("X-Pulse-Timestamp")
    is_new = timestamp is not None
    secret = new_secret if is_new else old_secret
    if not secret:
        raise ValueError("no secret to check it with")
    signed = timestamp.encode() + b"." + raw_body if is_new else raw_body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if is_new:
        expected = f"v1={expected}"
    given = headers.get("X-Pulse-Signature", "").split(",")
    if not any(
        hmac.compare_digest(expected.encode(), g.strip().encode()) for g in given
    ):
        raise ValueError("bad signature")
    if is_new and abs(time.time() - int(timestamp)) > WINDOW_S:
        raise ValueError("stale timestamp")
    alert = json.loads(raw_body)
    if is_new and alert["organization_id"] != organization_id:
        raise ValueError("another organization's alert")
    if is_new:
        return alert, alert["delivery_id"]
    return alert, f"{alert['organization_id']}/{alert['alert_id']}"
```

`headers` ignores the case of names, as every web framework's do; `raw_body` is the bytes received, before any parsing.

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
  the same versions with Debian's security fixes, and a log limit, and `redis` a memory limit. Their volumes are
  kept. v0.2.0 is still the version that runs, and for those seconds (4 on a small database; a large or busy one can take longer to
  stop):
  - some API requests and status pages answer 500, and `/ready` 503;
  - a check it was running or had queued may be lost. Nothing is recorded for it, and the monitor is next checked one
    interval later: up to a day later for the longest interval;
  - an alert it was sending may be lost: v0.2.0 does not send it again;
  - its worker reconnects, or exits and is started again by Docker.

  Run it at a quiet moment. If you go back before `make up`, by undoing DEPLOY.md's steps 2 and 1, both restart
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
- **No planned stop**: every migration since v0.2.0 works with v0.2.0 running, which CI's `compat` job proves.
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
  migrations is unapplied, is in [README → Rolling back](../../README.md#rolling-back).
- **Before a rollback to v0.2.0, list who was removed.** v0.2.0 does not know that a
  membership ended: after a rollback, and for the moments both releases run during an
  upgrade, a removed person is a member again. A deactivated account stays closed: its
  password is gone too. Print them, on the host, from Pulse's checkout:

  ```bash
  deploy/release compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"' <<'SQL'
  SELECT o.slug, u.email, u.is_active, m.user_id, m.id, m.role, m.removed_at, back.role AS back_as
  FROM memberships m
  JOIN users u ON u.id = m.user_id
  JOIN organizations o ON o.id = m.organization_id
  LEFT JOIN memberships back ON back.user_id = m.user_id
    AND back.organization_id = m.organization_id AND back.removed_at IS NULL
  WHERE m.removed_at IS NOT NULL
  ORDER BY o.slug, u.email;
  SQL
  ```

  Each has the access of `role` again, also who came back with another role
  (`back_as`), but for the deactivated (`is_active` is `f`), who cannot log in.
  v0.2.0 cannot remove them, so keep the time it runs short.

  **Where `back_as` is `owner`, act before the rollback**: v0.2.0 reads that person's old
  role, so nobody there could do what only an owner may. They transfer the ownership
  first (`POST /t/<slug>/ownership/`) to an admin who is not on the list. With no such
  admin, the organization has no owner's access until v0.3.0 runs again.

  **While v0.2.0 runs, each organization's owner makes every `admin` on the list a
  member**: `PATCH /t/<slug>/members/<id>/` with `{"role": "member"}`, `<id>` from the
  list. They then read, and change nothing. Never transfer the ownership to one of them.
- **Once v0.3.0 runs again after a rollback, clear what is left from it.** The
  people removed before are out again, but what they made, and what was given to them,
  stays: an invite or an API key they made works, a monitor may have them as contact and
  a team as a member. Removing them again answers 404 and clears nothing. List it, with
  the time v0.2.0 started, in UTC, in the first line:

  ```bash
  deploy/release compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"' <<'SQL'
  \set since '<YYYY-MM-DD HH:MM>'
  SELECT format($$
    SELECT %1$L AS organization, u.email, 'is the contact' AS what, 'monitor' AS type, c.id, m.id AS membership_id
      FROM %2$I.monitors c JOIN memberships m ON m.id = c.contact_id JOIN users u ON u.id = m.user_id
      WHERE m.removed_at IS NOT NULL
    UNION ALL
    SELECT %1$L, u.email, 'is in', 'team', t.team_id, m.id
      FROM %2$I.team_members t JOIN memberships m ON m.id = t.membership_id JOIN users u ON u.id = m.user_id
      WHERE m.removed_at IS NOT NULL
    UNION ALL
    SELECT %1$L, u.email, 'made', 'invite', i.id, NULL
      FROM invites i JOIN users u ON u.id = i.created_by_id
      WHERE i.organization_id = %4$s AND i.created_at >= %3$L AND EXISTS (
        SELECT FROM memberships m
        WHERE m.user_id = u.id AND m.organization_id = i.organization_id AND m.removed_at < i.created_at)
    UNION ALL
    SELECT %1$L, u.email, 'made', 'api_key', k.id, m.id
      FROM %2$I.api_keys k JOIN memberships m ON m.id = k.created_by_id JOIN users u ON u.id = m.user_id
      WHERE k.created_at >= %3$L AND m.removed_at < k.created_at
    $$, slug, schema_name, :'since' || ' UTC', id)
  FROM organizations WHERE purged_at IS NULL AND schema_name <> 'public' ORDER BY slug \gexec
  SQL
  ```

  It prints one table per organization. The `made` lines are the invites and API keys
  these people made since then; for one who came back, their own work too. The owner or
  an admin of the organization clears each:

  | Line | What clears it |
  | --- | --- |
  | `is the contact` | `DELETE /t/<slug>/monitors/<id>/contact/`, or `PUT` with the new contact. A 404: the monitor is deleted. Restore it (`POST /t/<slug>/monitors/<id>/restore/`), clear the contact, then delete it again (`DELETE /t/<slug>/monitors/<id>/`) |
  | `is in` | `DELETE /t/<slug>/teams/<id>/members/<membership_id>/` |
  | `made`, `invite` | `DELETE /t/<slug>/invites/<id>/`. A 404: it was used, revoked or has expired. Look in `GET /t/<slug>/members/` for someone they invited (`invited_by`) who should not be there |
  | `made`, `api_key` | `DELETE /t/<slug>/api-keys/<id>/` |

  Run it again: no `is the contact` and no `is in` is left. The `made` lines stay.

  **The list cannot show a monitor or a team they created, changed or deleted**: v0.2.0
  has no audit log. Ask each organization's owner to look through theirs. What v0.2.0 logs
  with who did it is a change of a role, an invite, an API key, a team's people or a
  monitor's contact, and a team's deletion. Those lines go with the `api` container, so
  keep them before you upgrade again:

  ```bash
  deploy/release compose logs --no-log-prefix api | grep '"action":' > rollback-changes.log
  ```

  `actor_id` is the `user_id` of the first list; for a contact, `actor_membership_id` is its `id`.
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

## Deprecated

None. Nothing in v0.2.0's API was deprecated, given a sunset or removed in this release: the changes a client
may notice, the invite answer's `token` and a "check now" that records nothing, are listed above.
