# Configuration

Every setting of a Pulse host, for its operator: each variable below, then making
and changing the key that seals secrets (_The secrets key_), and how many checks
open and resolve an incident (_Choosing N and M_).

All settings come from environment variables in `.env` (never committed).
`.env.example` lists the variables of a development host with placeholder values,
`.env.production.example` those of a production host, and `.env.backup.example`
those of the off-site copy. Some of the off-site copy's provider logins, such as
`AWS_SESSION_TOKEN`, are in none of them: the row of `PULSE_BACKUP_OFFSITE_<restic's
name>` lists them.

| Variable               | Description                                                           |
| ---------------------- | --------------------------------------------------------------------- |
| `DJANGO_SECRET_KEY`    | Keys three HMACs: the names in Redis of an email's wrong-password count and of its password-reset count, and the password mark of a login waiting for its second-factor code. Nothing else is signed with it. Required. Rotating it: [SECURITY.md](../SECURITY.md), _Secrets_, _Rotating DJANGO_SECRET_KEY_. |
| `DJANGO_DEBUG`         | `true` for local development, `false` otherwise. Defaults to `false`. |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hostnames Django will serve. Include `api` if Pulse monitors itself. Blank (the default): none, so every request is refused. |
| `WEB_CONCURRENCY`      | gunicorn worker processes in `api`. 1–50, default `2` (`pulse.E046`). Each needs about 200 MiB of `PULSE_API_MEMORY`: `768m` for `3`. One fewer request that waits (a "check now", a slow DNS lookup, a long reliability report, an answer over 2 MB) runs at once, so none takes the last process; with `1`, each stops the API until it ends ([ADR 0010](adr/0010-check-deadline.md), [ADR 0015](adr/0015-ssrf-guard.md), [ADR 0053](adr/0053-deployment-artefact.md#amended-2026-12-26-slow-clients), [ADR 0065](adr/0065-reports-by-time.md), part 6). |
| `PULSE_LOG_LEVEL`      | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, for every process. Defaults to `INFO`. `DEBUG` adds a line for each healthy check ([OPERATIONS.md, _What a check writes_](OPERATIONS.md#what-a-check-writes)) and the libraries' own. |
| `PULSE_LOG_DRIVER`     | The [log driver](https://docs.docker.com/engine/logging/configure/) of every container, read by Compose. Blank or `local`, the default: Docker keeps the newest 100 MB of each. Any other driver needs the host set up first, and `json-file` has no limit until then ([OPERATIONS.md, _How long logs are kept_](OPERATIONS.md#how-long-logs-are-kept)). |
| `PULSE_DEPENDENCY_TIMEOUT_S` | Seconds to wait for Postgres (any connection) or Redis (the `/ready` ping) before calling it unreachable, and each signal's budget in `/ready/pipeline`. 1–10, default `2`. |
| `PULSE_METRICS_TOKEN` | Shows which signal failed in `/ready/pipeline` to `Authorization: Bearer <it>`. Blank (the default): to nobody. At least 32 characters (`pulse.E041`); generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `POSTGRES_DB`          | Database name. Required.                                              |
| `POSTGRES_USER`        | Database user. Required.                                              |
| `POSTGRES_PASSWORD`    | Database password. Required.                                          |
| `POSTGRES_HOST`        | Database host. Required: `postgres` (the compose service name) inside Docker. A Postgres of your own logs refused statements with their values until its parameters are set as in [OPERATIONS.md, _Postgres's own log_](OPERATIONS.md#postgress-own-log). |
| `POSTGRES_PORT`        | Database port inside the Docker network. Defaults to `5432`.          |
| `PULSE_FAIL_THRESHOLD` | Failed checks in a row that open an incident; 9 failed of the last 30 do too (_Choosing N and M_). 1–10 and at most `PULSE_RAW_CHECK_DAYS`, default `3`. |
| `PULSE_OK_THRESHOLD`   | Successful checks in a row before an ordinary outage resolves; an intermittent fault or a repeat takes 10. 1–10 and at most `PULSE_RAW_CHECK_DAYS`, default `2`. |
| `PULSE_RAW_CHECK_DAYS` | Days a check is kept as its own row before only its hour's sums remain. 1–365 and at least both thresholds, default `7`. |
| `PULSE_DAILY_ROLLUP_DAYS` | Days each monitor's daily figures (`check_days`) are kept: the reliability report reads no older period. 92–3660 (below 92, a day could go before the hourly rows it is summed from), default `400`, the current month and the 12 before it. Lowering it deletes the older days at the next hourly run; raising it keeps more from then on, never brings back what was deleted. Each day costs one row per monitor (200,000 rows for 500 monitors at 400 days). |
| `PULSE_LOW_COVERAGE_PERCENT` | The reliability report flags a monitor, a team or the organization whose coverage, the share of the monitored time its checks stand for, is below this percent (`low_coverage`, a note, and no verdict on a target). Each day keeps the value it was stored with, soon after midnight UTC, and a period requires the mean of its days' values ([ADR 0065](adr/0065-reports-by-time.md), part 4): a change counts from the first day not stored yet and moves no past period. 50–100 (`pulse.E040`), default `90`. |
| `PULSE_BACKUP_INTERVAL_HOURS` | Hours between dumps, counted from 02:00 UTC ([README, _Backups_](../README.md#backups)). 1–168, default `24`. Up to this much data can be lost. With a number that divides 24 the dumps are at the same hours every day. `1` in `.env.production.example`, the proposed RPO (ADR 0052). Read by `backup` only, which refuses to start, naming it, outside the range. |
| `PULSE_BACKUP_KEEP_DAYS` | Days of dumps kept. 1–365, default `7`. After each dump, those older than the newest dump at least this many days older than it are removed, so one that old always stays: with daily dumps, 8. Read by `backup` only. |
| `PULSE_SIGNUP` | `closed` (default): `POST /signup` works only with an invitation, and the operator creates each organization ([OPERATIONS.md, _Onboarding a customer organization_](OPERATIONS.md#onboarding-a-customer-organization)); without one it answers 403 `signup_closed`. `open`: anyone who reaches `/signup` creates an account and an organization, with no email verification, bounded only by `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` ([SECURITY.md](../SECURITY.md), _1_). Which one an installation runs is the operator's choice; any other value stops api, worker, deliveries, scheduler and beat at start (pulse.E024). |
| `PULSE_BACKUP_OFFSITE_REPOSITORY` | In `.env.backup`, read by `backup` only, like every `PULSE_BACKUP_OFFSITE_*` ([README, _The off-site copy_](../README.md#the-off-site-copy)). restic's address of the off-site repository, any remote kind restic supports: `rest:`, `s3:`, `sftp:`, `b2:`, `azure:`, `gs:`, `swift:`. Blank, the default: no off-site copy. A local path, `rclone:` or another kind stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse, never printing the value. |
| `PULSE_BACKUP_OFFSITE_PASSWORD` | The repository's password; required with a repository. Losing it makes every copy unreadable: keep it in the secret store with a sealed copy apart. |
| `PULSE_BACKUP_OFFSITE_<restic's name>` | The storage's credentials, under restic's own names: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (both required with `s3:`), `AWS_DEFAULT_REGION`, `AWS_SESSION_TOKEN`, `RESTIC_REST_USERNAME`, `RESTIC_REST_PASSWORD`, `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY`, `AZURE_ACCOUNT_NAME`, `AZURE_ACCOUNT_KEY`, `AZURE_ACCOUNT_SAS`, `AZURE_ENDPOINT_SUFFIX`, `GOOGLE_PROJECT_ID`, `GOOGLE_APPLICATION_CREDENTIALS` (the JSON key's content, not a path), and Swift's `OS_*` and `ST_*` (the list is `RESTIC_BACKEND` in `backup/backup.py`). `.env.backup.example` lists the others but not `AWS_SESSION_TOKEN`, `AZURE_ACCOUNT_SAS` or `AZURE_ENDPOINT_SUFFIX`, and names `OS_*` and `ST_*` only as groups. A name restic does not read stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse. |
| `PULSE_BACKUP_OFFSITE_FETCH_ONLY` | `true` (or `1`, `yes`, `on`) on a machine that rehearses a restore with production's `.env.backup`: it lists and fetches copies, and never uploads, checks, prunes, unlocks or makes a repository, whatever its login may do. Blank or `false` (or `0`, `no`, `off`), the default: copies as above. Any other word stops the off-site copy (never the local dumps or restores): `backup` turns unhealthy naming the variable, and the off-site commands refuse. |
| `PULSE_BACKUP_OFFSITE_SSH_KEY`, `PULSE_BACKUP_OFFSITE_SSH_KNOWN_HOSTS` | Both required with `sftp:`: the private key (in double quotes across its lines, or on one line with `\n`) and the server's `known_hosts` line. Written to files only while restic runs, mode 0600, outside the `backups` volume. |
| `PULSE_BACKUP_OFFSITE_KEEP_DAYS` | Days of copies kept off-site, counted back from the newest copy, pruned at most once a day. 0–3650, default `35`. `0` never prunes from Pulse (an append-only rest-server prunes on its own machine). |
| `PULSE_SIGNUP_LOCK_TIMEOUT_MS` | Milliseconds a signup waits for any lock (its turn to create its organization, they are created one at a time, or another signup with the same email) before answering 503. 100–30,000, default `2000`. |
| `CELERY_BROKER_URL`    | The queue. `redis://redis:6379/0` inside Docker. Required.            |
| `PULSE_DELIVERY_TIMEOUT_S` | Seconds each step of one attempt to a destination may take (connecting, sending, reading the answer; for a mail, each SMTP read, at most 10 s); a stalled attempt is stopped after twice this plus 5 s, a mail after 13 reads plus 5 s. 1–30, default `5` (`pulse.E028`). |
| `PULSE_DELIVERY_RETRY_MINUTES` | Minutes a delivery that keeps failing is retried, from its first attempt. One that waits longer, for a receiver's `Retry-After` or the organization's 600 attempts an hour, gets one more try after it. 5–360, default `30` (`pulse.E029`); at most the age limit below (`pulse.E036`). |
| `PULSE_DELIVERY_MAX_AGE_HOURS` | Hours after its event that a delivery may still be sent; older ones are `expired`. 1–168, default `48` (`pulse.E030`). |
| `PULSE_REDIS_URL`      | Redis for the cache and the check locks. Defaults to `redis://redis:6379/1`, a different database from the broker's. |
| `PULSE_STATUS_CACHE_SECONDS` | Seconds a status page is served from the cache. 0–300, default `15`; `0` turns the cache off. |
| `PULSE_GRACE_DAYS` | Days a deleted monitor, destination or organization can be restored. 1–90, default `30`. Stored on what is deleted, as `purge_after`: changing it never shortens or extends what was already deleted. It does not set how long raw checks (`PULSE_RAW_CHECK_DAYS`) or dumps (`PULSE_BACKUP_KEEP_DAYS`) are kept, except a deleted organization's raw checks ([OPERATIONS.md, _What the grace period keeps_](OPERATIONS.md#what-the-grace-period-keeps)). |
| `PULSE_PURGE_ENABLED` | The daily purge of what is past its grace period ([OPERATIONS.md, _The purge_](OPERATIONS.md#the-purge)). `true` (default) or `false`: off, it logs what it would remove and removes nothing, and every start warns (`pulse.W004`) outside development. |
| `PULSE_SLUG_REUSE_DAYS` | Days a purged organization's slug stays held before anyone may take it ([OPERATIONS.md, _The purge_](OPERATIONS.md#the-purge)). 30–3,650, default `90`. Stored on the row at the purge: changing it changes no hold already given. |
| `PULSE_JWT_SECRET`     | Signs access tokens. Required, at least 32 characters (`pulse.E006`), and it must differ from `DJANGO_SECRET_KEY`: nothing checks that, so generate each separately. Changing it makes every access token fail; refresh tokens keep working. After a leak: [SECURITY.md](../SECURITY.md), _8. Using a stolen token_. |
| `PULSE_SECRETS_KEY`    | Seals the secrets Pulse keeps in the database: a webhook's or Slack destination's URL, a webhook's signing secret, and every account's second-factor (TOTP) secret. Required, a Fernet key (32 bytes in URL-safe base64); a process with a malformed one stops at start (`pulse.E026`), and with `DJANGO_DEBUG` off one with a placeholder key published in this repository, such as `.env.example`'s (`pulse.E033`). Kept apart from the dumps: without it a restored database's destinations cannot be read, nor its second factors checked (_The secrets key_). |
| `PULSE_SECRETS_KEY_PREVIOUS` | The key before a change, only to open what it sealed, until `make reencrypt-secrets` reports none remaining. Blank by default; set and not a Fernet key, it stops every process at start (`pulse.E027`). |
| `PULSE_JWT_TTL_SECONDS` | Seconds an access token is valid after `/login`, `/login/mfa`, `/token/refresh` or `/reauth`. 60–86400, default `900`. The session itself lasts 30 days, fixed. A session used within this time is spared by the limit of 10 sessions a person (up to 20). |
| `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` | Comma-separated hostnames on private addresses that alert destinations may point at (`catcher` in development). Default: none, and empty in production (`.env.production.example`). A separate list from monitors': a host monitors may check is not thereby allowed to receive alerts. A name here opens the same addresses as in `PULSE_ALLOWED_PRIVATE_HOSTS`, below. Never list `api`: an alert would call Pulse itself ([SECURITY.md](../SECURITY.md), _3_). |
| `PULSE_SLACK_WEBHOOK_BASE` | What every Slack destination URL must start with. Default `https://hooks.slack.com/services/`; an `http(s)` URL with a host and a final `/`, or every process stops at start (`pulse.E035`). |
| `PULSE_ALLOWED_PRIVATE_HOSTS` | Comma-separated hostnames on private addresses that monitors may point at: your own targets, and `api` for Pulse itself (`flaky,shop,api` in development). Default: none. Empty in production (`.env.production.example`): every organization shares this list, so a client could probe whatever is on it ([SECURITY.md](../SECURITY.md), _3_). A name opens `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10` and `fc00::/7` only; on any other internal address, an address a cloud keeps for itself (metadata, DNS, time) or the address of Pulse's own Postgres or Redis, whatever the port, it stays refused (`blocked`, [ADR 0071](adr/0071-addresses-no-allow-list-opens.md)). |
| `PULSE_RATE_LIMIT_PER_MINUTE` | Requests per minute from one client address, on the API. 1–6000, default `60`. |
| `PULSE_AUTH_RATE_LIMIT_PER_MINUTE` | The same, on `/login`, `/reauth` and `/signup` together; and, each with its own count, on `/login/mfa` and `/me/mfa/confirm` together, and on `/password-reset/confirm`. 1–60, default `5`. |
| `PULSE_WRONG_KEY_LIMIT_PER_MINUTE` | Well-formed API keys a minute from one address that are no usable key (unknown, revoked, expired). Over it, every key from that address, a valid one too, gets 429 until the next minute. 1–60, default `10`. |
| `PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR` | Wrong second-factor codes an hour for one account, on every route that checks one (`/login/mfa`, `/reauth`, `/me/mfa/confirm`), from every address together. Over it, even the right code waits for the next hour (ADR 0056). 1–60, default `10` (`pulse.E038`). |
| `PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE` | Wrong passwords a minute on `/login` for one email, from every address together, and on `/reauth` for one session. Over it, even the right password waits for the next minute. 1–60, default `10`. |
| `PULSE_NUM_PROXIES`    | Proxies in front of Pulse that add to `X-Forwarded-For`. 0–5, default `0`: the header is ignored. `1` behind one TLS proxy; `2` with a load balancer or CDN in front of that proxy ([DEPLOY.md, _TLS in front of Pulse_](DEPLOY.md#tls-in-front-of-pulse)). |
| `PULSE_HTTPS`          | `true` only behind a TLS proxy that sets `X-Forwarded-Proto` ([DEPLOY.md, _TLS in front of Pulse_](DEPLOY.md#tls-in-front-of-pulse)): plain HTTP is then redirected to HTTPS, except `/health`, `/ready` and `/ready/pipeline`, and answers carry HSTS. Default `false`. |
| `PULSE_HSTS_SECONDS`   | With `PULSE_HTTPS`, seconds browsers keep to HTTPS for this host once they saw it. 0–63,072,000, default `31536000` (a year); `0` sends no HSTS. Without `includeSubDomains` or `preload` ([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md)). |
| `PULSE_EMAIL_HOST`     | The SMTP relay every message goes through ([OPERATIONS.md, _Sending mail_](OPERATIONS.md#sending-mail)). Blank (the default) turns mail off: nothing that sends mail works, and `make send-test-email` says so. `mailpit` in development. With `DJANGO_DEBUG` false, `mailpit` is a warning at start (`pulse.W001`). |
| `PULSE_EMAIL_PORT`     | The relay's port. 1–65,535, default `587`; usually `587` with `starttls`, `465` with `tls`; `1025` for Mailpit. |
| `PULSE_EMAIL_USER`     | The relay's login. Blank for none; Pulse logs in only when both it and the password are set. ASCII characters only (`pulse.E023`): SMTP sends the login in ASCII. |
| `PULSE_EMAIL_PASSWORD` | The relay's password: a secret, never logged ([SECURITY.md](../SECURITY.md), _Secrets_, _The relay's password_). ASCII characters only (`pulse.E023`). |
| `PULSE_EMAIL_SECURITY` | `starttls` (default: plain connection, then STARTTLS, refused if the relay does not offer it), `tls` (encrypted from the first byte) or `none`. The relay's certificate is checked against its host name. `none` only with `DJANGO_DEBUG` true and no password (`pulse.E020`, `pulse.E021`). |
| `PULSE_EMAIL_FROM`     | The sender of every message: `alerts@example.com` or `Pulse <alerts@example.com>`, on a domain whose SPF, DKIM and DMARC name the relay. Required when `PULSE_EMAIL_HOST` is set. Quote it in `.env` when it has a space. |
| `PULSE_EMAIL_MAX_PER_MINUTE` | Messages a minute from the whole installation, every organization together; set it to the relay's own limit. 1–10,000, default `60`. Each organization also has `emails_per_hour`, 100 (`orgs/limits.py`). Over either, a message is held back and its caller told how long to wait. |
| `PULSE_PUBLIC_URL`     | Where people open Pulse, such as `https://pulse.example.com`: the links Pulse mails (a password reset, an invite) start with it, the token after a `#`. Scheme and host, an optional port, nothing after. Required when `PULSE_EMAIL_HOST` is set, and `https://` unless `DJANGO_DEBUG` is true (`pulse.E031`). `http://localhost:8100` in development. |
| `PULSE_PASSWORD_RESET_LINK_MINUTES` | Minutes a mailed password reset link works. 5–120, default `30` (`pulse.E032`). |
| `PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR` | Password reset requests an hour for one email, whether or not it has an account; over it the answer is still 202 and no mail goes. 1–20, default `3` (`pulse.E032`). |
| `COMPOSE_PROFILES`     | Read by Docker Compose, not Pulse. `demo` (in `.env.example`) also starts `catcher`, `flaky` and `mailpit`. Never on a production host, where `proxy` starts the shipped TLS proxy ([DEPLOY.md, _The shipped proxy_](DEPLOY.md#the-shipped-proxy)). |

Read by Pulse, and not set by you in `.env`:

| Variable | Description |
| --- | --- |
| `PULSE_OPERATOR`, `PULSE_RAN_BY` | Set by `make` for one command: `OPERATOR=<your name>` becomes `PULSE_OPERATOR`, and your host login `PULSE_RAN_BY`. The operator commands and `backup.py` write them to the operator log; without them, the login the command runs as. |
| `PULSE_WEBHOOK_URL`, `PULSE_WEBHOOK_TIMEOUT_S`, `PULSE_ALERT_MAX_ATTEMPTS` | Retired: no longer read, only noticed. Pulse starts and names each at every start (`pulse.I001`, `pulse.W002`, `pulse.W003`, [README, _Troubleshooting_](../README.md#troubleshooting)); remove them from `.env` once the release before is no longer needed for a rollback. |

Read by Docker Compose on a production host only (`compose.release.yaml` and the
proxy), never by Pulse: `.env.production.example` has them, `.env.example` does not.
What each one does on the host: [docs/DEPLOY.md](DEPLOY.md),
[ADR 0053](adr/0053-deployment-artefact.md).

| Variable | Description |
| --- | --- |
| `PULSE_VERSION` | The released tag the host runs. Required on a production host; without it the make targets run the development stack. |
| `PULSE_REGISTRY` | A mirror the images are pulled from instead, without a trailing `/`. Unset by default: each image comes from where its release's `release-images.txt` says it was published. Images copied to the mirror keep their names and tags: `make verify-release` checks that each tag names the digest the release published. |
| `PULSE_BACKUP_VERSION` | The `pulse-backup` tag, when it must differ from `PULSE_VERSION`: only to roll back to v0.2.0, which published none. Unset by default. |
| `PULSE_IMAGE`, `PULSE_DIGEST`, `PULSE_BACKUP_IMAGE`, `PULSE_BACKUP_DIGEST` | Never in `.env`: `deploy/release compose` sets them to the image names and digests recorded in `.release-images`, and its value wins over any other. Without them `compose.release.yaml` refuses to start. |
| `PULSE_API_MEMORY`, `PULSE_WORKER_MEMORY`, `PULSE_DELIVERIES_MEMORY`, `PULSE_SCHEDULER_MEMORY`, `PULSE_BEAT_MEMORY`, `PULSE_REDIS_MEMORY`, `PULSE_BACKUP_MEMORY`, `PULSE_PROXY_MEMORY` | The memory a container may use before it is killed and restarted, in Docker's units (`512m`, `1g`). Defaults `512m`, `960m`, `768m`, `256m`, `192m`, `128m`, `128m`, `384m`. The proxy's goes with the connections its firewall lets through: [DEPLOY.md](DEPLOY.md#the-shipped-proxy). Postgres has none. |
| `PULSE_WORKER_CONCURRENCY` | Checks (and periodic jobs) the worker runs at once, on a release host; `deliveries` runs 4 at once whatever it says. Default `4`. Raise `PULSE_WORKER_MEMORY` with it. |
| `PULSE_DOMAIN` | The host name the shipped proxy serves and gets a certificate for. Required with `COMPOSE_PROFILES=proxy`; the proxy stops at start without it. |
| `PULSE_PROXY_TLS` | Where the shipped proxy's certificate comes from: `acme` (Let's Encrypt; public DNS and port 80 needed) or `internal` (Caddy's own authority, not trusted by browsers: staging). Required with `COMPOSE_PROFILES=proxy`, no default. |
| `PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT` | The host ports the shipped proxy answers HTTP and HTTPS on. Defaults `80` and `443`; keep them on a real host: Let's Encrypt (`acme`) reaches the host on 80 and 443, and the proxy's redirect to HTTPS names no port. Other values are for a test machine where those ports are taken, such as CI. |

A production host starts from `.env.production.example` instead
(`cp .env.production.example .env`): the same variables, with `DEBUG` off, an empty
private-host allow-list, `PULSE_HTTPS=true`, one proxy, mail off until a relay is
set (`starttls`), and the secrets blank. Until each blank one is set, `api`, `worker`, `deliveries`, `scheduler` and `beat`
stop at start, naming it. `make deploy-check` then says whether `.env` is fit for
production.

Parsing is done by the typed readers in `config/env.py` (`env_str`, `env_bool`,
`env_int`, `env_list`): a blank value counts as unset, a boolean accepts only
`true`/`false`/`1`/`0`, and a value that can't be parsed fails at startup with the
variable's name. `tests/config/` covers them with Hypothesis. A value that parses
but is outside the range in the table stops `api`, `worker`, `deliveries`, `scheduler` and `beat` as they
start, with its `pulse.E0xx` line ([README, _Troubleshooting_](../README.md#troubleshooting)).

An organization's own limits are not variables: every organization has the defaults
in `orgs/limits.py` ([ADR 0039](adr/0039-limits-as-data-and-api-keys.md)),
changed there until limits are stored per organization: 50 API keys, 120 requests a
minute with one key and 600 with all of them, 100 mails an hour, 3 resends of one
invite an hour, 2 deliveries sent at once and 600 attempts an hour, and one test of a
destination a clock minute and ten a clock hour (`destination_pings_per_minute`,
`destination_pings_per_hour`; the test at its creation is not counted, [README, _Alert
destinations_](../README.md#alert-destinations)), and 60 deliveries sent again by hand a clock hour
(`manual_retries_per_hour`, [README, _The delivery log_](../README.md#the-delivery-log)).

## The secrets key

`PULSE_SECRETS_KEY` seals every secret Pulse keeps in the database: the
destinations' webhook URLs, webhook secrets and Slack URLs, and every account's
second-factor (TOTP) secret ([ADR 0046](adr/0046-destinations.md),
[ADR 0056](adr/0056-mfa.md)). Each installation makes its own, once,
on the host, with the host's own Python (no stack or package needed):

```bash
python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

`secrets.token_bytes(32)` is 32 random bytes; `base64.urlsafe_b64encode(...)`
turns them into a Fernet key, which `.decode()` prints as the 44 characters to
paste into `.env` as `PULSE_SECRETS_KEY=`. Keep a copy where the other keys are kept, never with the
dumps: the dumps hold the sealed secrets, and the two together open them.

**Lost.** With every copy of the key gone, no webhook or Slack destination can
be read or sent to, and no authenticator app's code can be checked: `/login/mfa`
and `/reauth` answer 503 to an app's code, and the api logs `mfa secret
unreadable` at ERROR. A new key lets Pulse start; each of those destinations is
then entered again, and a webhook's receiver given its new secret. Each person
with a second factor logs in with one of their recovery codes, which are not
sealed, and moves the factor to their phone again ([README, _API_, _A second factor_](../README.md#api), "A new
phone"); one with no recovery code left asks the operator for
`make mfa-reset` ([OPERATIONS.md, _Resetting someone's second factor_](OPERATIONS.md#resetting-someones-second-factor)). `make check-secrets`
counts the secrets that do not open.

**Changing it**, after a leak or on a schedule. Each step on the host, in the
checkout:

1. In `.env`, set `PULSE_SECRETS_KEY_PREVIOUS` to the current key and
   `PULSE_SECRETS_KEY` to a new one (generated as above). Undo: put the old key
   back in `PULSE_SECRETS_KEY` and blank `PULSE_SECRETS_KEY_PREVIOUS`.
2. `make up`. Restarts `api`, `worker`, `deliveries`, `scheduler` and `beat` with both keys: new secrets
   are sealed with the new key, old ones still open with the previous. Undo: the
   undo of step 1, then `make up`; nothing sealed under the new key yet opens
   without it, so do this only before step 3.
3. `make reencrypt-secrets OPERATOR=<your name>`. Seals every secret again with
   the new key, first the accounts' second factors in `public`, then organization
   by organization, and prints `public: reencrypted <n>`, then
   `<public id>: reencrypted <n>` for each organization, then
   `remaining under another key: <n>`; each batch of up to 500 secrets moved
   gets a `secrets.reencrypted` entry in the operator log, with your name and
   its count, written with the batch. Safe to run
   again. A secret no key opens is named in an ERROR line of its output, with its
   organization and id, and the command fails.
   Undo: in `.env`, swap the values of `PULSE_SECRETS_KEY` and
   `PULSE_SECRETS_KEY_PREVIOUS`, then `make up`, then
   `make reencrypt-secrets OPERATOR=<your name>`.
4. Once it printed `remaining under another key: 0`: blank
   `PULSE_SECRETS_KEY_PREVIOUS` in `.env`, then `make up`. Undo: set it again,
   then `make up`.

**After a leak**, the steps above are not enough on their own. A dump taken
before the change (kept `PULSE_BACKUP_KEEP_DAYS` days, and any copy made of it)
still opens with the leaked key. So when the key leaked together with a dump, the
database or the host, treat every webhook URL, webhook secret and Slack URL as
known: replace each at its source (a new Slack incoming webhook; for a webhook, a
new signing secret, which until secrets can be rotated means deleting the
destination and creating it again, and a new URL when its token is in the URL),
then change the key as above. Treat every second-factor secret as known too: the
factor then stands only on the password, so ask every person with one to move it
to a new secret ([README, _API_, _A second factor_](../README.md#api), "A new phone", with the same app).

**Upgrading to the release that brings it.** `PULSE_SECRETS_KEY` is required
from that release on: set it in `.env` before the new release starts, or `api`,
`worker`, `deliveries`, `scheduler` and `beat` stop at start naming it.

## Choosing N and M

N is `PULSE_FAIL_THRESHOLD`, the failed checks in a row that open an incident, and
M is `PULSE_OK_THRESHOLD`, the passed checks in a row that resolve it ([README,
_Incidents and flap protection_](../README.md#incidents-and-flap-protection)). A fault
that is never N in a row opens an incident at 9 failed of the last 30 checks, and it
takes 10 passes to end, as an outage does soon after another: those three numbers are
constants, not settings ([ADR 0004](adr/0004-incident-detection.md), amended 2026-12-25).

The number that matters is not N itself but **time to detect = N × `interval_s`**:
with the defaults and a 30 s interval, Pulse needs 90 s to open an incident and
60 s to resolve one. At a one-hour interval the same three checks take 3 hours, at
24 hours (the largest `interval_s`) 3 days: above about an hour, an outage takes
long to be noticed. 3-then-2 is not derived from our targets; it is the shape most
systems default to. HAProxy health checks default to `fall 3` / `rise 2`, and three
consecutive failures is also the default for Kubernetes probes (`failureThreshold`),
AWS Route 53 health checks (`FailureThreshold`, 3 × 30 s: the same 90 s) and
UptimeRobot. One failed check is noise (Azure reports that about 80% of single
failures disappear on retry), so two is the minimum debounce and three adds a margin.

Both settings must be between 1 and 10, the cap Route 53 and ALB use. A larger N
does not make detection safer: it needs N *consecutive* failures, so a target that
flaps is found by the 9 of 30 only, after more checks. The bound is enforced by a
Django system check (`core/system_checks.py`, error id `pulse.E001`) that runs on
`manage.py check`, `migrate_all` and `runserver`, and every time `api`, `worker`,
`deliveries`, `scheduler` or `beat` starts: each exits with the check's message instead of silently muting a
monitor, also after `docker compose up -d` with an edited `.env`, which recreates
the containers and runs no `migrate_all`
([ADR 0032](adr/0032-settings-checks-at-start.md)). To detect slower, raise
`interval_s` instead, up to 86,400 s.

Both must also fit in the raw checks kept. The rules read raw checks only, and
those are kept `PULSE_RAW_CHECK_DAYS` days (7), so a monitor checked once a day
never has more than seven or eight of them. With `PULSE_FAIL_THRESHOLD=10` such a
monitor would never open an incident, and its status page would show `up` through
the whole outage; with `PULSE_OK_THRESHOLD=10` its incident would take ten days to
resolve. So the same startup check refuses a threshold when it × 86,400 s (the longest
`interval_s`) is more than `PULSE_RAW_CHECK_DAYS` days (`pulse.E014`): with the
default 7 days, each threshold is at most 7. The message names the setting and both ways out:

```text
?: (pulse.E014) PULSE_FAIL_THRESHOLD=8 is more checks than PULSE_RAW_CHECK_DAYS=7 days safely keep for a monitor checked every 86400 s (the longest interval_s): that monitor might never open an incident.
	HINT: Set PULSE_FAIL_THRESHOLD to 7 or less, or PULSE_RAW_CHECK_DAYS to 8 or more.
```

8 is refused although it often works: eight daily checks span exactly seven days,
and the hourly delete cuts at the top of the hour, so the oldest survives only
when the newest check is on time. [ADR 0004](adr/0004-incident-detection.md)
has the timeline, the options and when to revisit them.

**Reading time to detect.** Every monitor answer shows `time_to_detect_s` and
`time_to_resolve_s`. `time_to_detect_s` is about the longest an outage goes
unnoticed: the outage starts somewhere between two checks, so the incident opens
between (N − 1) and N intervals after it began, plus the last check's own time (up
to `timeout_s`) and up to 10 s waiting for the scheduler's tick. Acme's 10 s monitor
answers 30: Acme hears within about half a minute. Globex's daily monitor answers
259,200: an outage can go three days unnoticed. Pulse accepts that on purpose, the
customer chose the interval, and the number makes the choice visible. To shorten
it, lower `interval_s`. `time_to_resolve_s` reads the same way for the time an
incident stays open after the URL is back: for an ordinary outage. An incident of the
pattern `repeat` or `intermittent` takes its own `recovery_passes`.

### Slow monitors

The 9 of 30 and the 10 passes hold for a monitor checked at least every 5.6 hours. A
slower one has fewer checks in a week, so it keeps the proportions, never below N and M.
With N = 3 and M = 2, by days of raw checks kept (`PULSE_RAW_CHECK_DAYS`):

| Interval | 7 days or more: opens at, ends after | 3 days: opens at, ends after |
| --- | --- | --- |
| 10 s to 2.4 h | 9 failed of 30, 10 passes | 9 of 30, 10 |
| 5 h | 9 of 30, 10 | 5 of 14, 5 |
| 5.6 h | 9 of 30, 10 | 4 of 12, 4 |
| 6 h | 9 of 28, 10 | 4 of 12, 4 |
| 8 h | 7 of 21, 7 | 3 of 9, 3 |
| 12 h | 5 of 14, 5 | 3 of 6, 2 |
| 16 h | 3 of 10, 4 | 3 of 4, 2 |
| 24 h | 3 of 7, 3 | 3 of 3, 2 |

The formula, with T the interval in seconds and D the days kept: the window is
W = min(30, min(D, 7) × 86,400 ÷ T, rounded down), at least N; it opens at
W × 9 ÷ 30, rounded up, at least N, and ends after W × 10 ÷ 30, rounded up, at least M.

- **Raising D above 7 changes nothing** while N is at most 7: the window never reaches
  further back than a week.
- **Lowering D below 7** makes new incidents easier to open and to end on monitors slower
  than D × 48 minutes. Incidents already open keep the passes they opened with, and the
  hourly delete leaves the checks they need.

### Tuning them

The values are a starting point, to be tuned from real incidents. `opened_at`,
`resolved_at` and the check history give the signals; each one points at one knob:

| Symptom in the data                                          | Diagnosis                            | Knob                                   |
| ------------------------------------------------------------ | ------------------------------------ | -------------------------------------- |
| Many incidents resolve almost as soon as they open           | N too low, or `timeout_s` too tight  | raise N, or lengthen `timeout_s` first |
| `intermittent` incidents that nobody acts on                 | `timeout_s` or the slow threshold too tight | lengthen it: the 9 of 30 is not a setting |
| Long gap between the first failed check and the incident     | N too high for the interval          | lower N, or shorten `interval_s`       |
| Many incidents of the pattern `repeat`                       | M too low                            | raise M                                |
| Incident stays open while checks have been green for a while | M too high, or a `repeat` or `intermittent` one waiting for its 10 passes | lower M; for the others, a shorter `interval_s` |
| Some monitors too noisy, others too quiet                    | global knobs don't fit every target  | per-monitor overrides (not built yet)  |

Nobody auto-tunes these counts: adaptive products (Datadog anomaly monitors,
Dynatrace baselining) learn *metric* baselines and need weeks of history. Sources:
[HAProxy health checks](https://www.haproxy.com/documentation/haproxy-configuration-tutorials/reliability/health-checks/),
[Kubernetes probes](https://kubernetes.io/docs/concepts/workloads/pods/probes/),
[Route 53 HealthCheckConfig](https://docs.aws.amazon.com/Route53/latest/APIReference/API_HealthCheckConfig.html),
[ALB health checks](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/target-group-health-checks.html),
[Google SRE Workbook, Alerting on SLOs](https://sre.google/workbook/alerting-on-slos/).
