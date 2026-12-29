# 42. Production defaults on one Compose host

- Status: accepted, amended 2026-12-14 (the proxy, the `deliveries` container, no alert receiver to set),
  2026-12-17 (`/ready/pipeline` exempt from the HTTPS redirect) and 2026-12-28 (no proxy is shipped)
- Date: 2026-12-10 (production-readiness review of 2026-12-10, items A2b, A3b for Compose, A3c)

## Context

Where Pulse will run is not decided yet (Kubernetes, a managed platform, or one host). Until then the one
documented way to run it is Docker Compose on one host, from `compose.yaml` and a `.env`. Before this decision
that host:

- stayed down after a crash or a reboot: only `backup` had a restart policy. `up --wait` returned as soon as api,
  worker and beat were running, booted or not, because they had no health check;
- kept Redis in an anonymous volume with Redis 7's default hourly snapshot. A crash lost up to an hour of queue,
  and `down` then `up` lost all of it. A queued or retrying `send_alert` that is lost leaves its alert `pending`
  for good;
- started from `.env.example`: `DEBUG` on, the demo hosts `flaky,shop,api` on the private-host allow-list that every
  organization shares, and alerts sent by default to `catcher`, a test receiver a production host does not run;
- had no HTTPS settings. Behind a TLS proxy, links Pulse builds said `http://`, no HSTS was sent, and port 8100
  listened on every interface, so anyone reaching it directly could forge `X-Forwarded-For`;
- built `catcher` and `flaky` on every release;
- could not pass `manage.py check --deploy`: besides the HTTPS warnings, `mail.E001` (an error) for the console
  email backend, though Pulse sends no email.

## Decisions

### 1. Restart policy: `unless-stopped` on api, worker, beat, redis and postgres

| Option | Gives | Costs |
| --- | --- | --- |
| `always` | back after anything | also restarts what someone stopped on purpose (`make loadtest-up` stops worker and beat; `make restore-clear-redis` stops api, worker and beat) |
| `on-failure` | back after a crash | a process that exits 0 (a SIGTERM from inside) stays down, and so does everything after a reboot |
| **`unless-stopped`** | back after a crash and a reboot; stays down after `docker compose stop` or `make down`; what `backup` already had | a development stack left up starts again when Docker starts |

It is in `compose.yaml`, so development and production behave the same.

### 2. Health checks on api, worker and beat; they restart nothing

Docker restarts a container when its process exits, never because it is unhealthy. A health check gates
`up --wait` and `depends_on`, and shows in `docker compose ps`. An autoheal container would restart unhealthy
ones, but it needs the Docker socket, which is root on the host: rejected. The orchestrator chosen later
restarts on its own probes.

| Service | Probe | Unhealthy means |
| --- | --- | --- |
| api | `GET http://localhost:8000/health` with Python's urllib (the image has no curl) | gunicorn does not answer. Never `/ready`: a Postgres blip or a migration window must not mark the api dead (ADR 0018) |
| worker | `celery inspect ping --destination celery@$HOSTNAME --timeout 10` | this container's worker does not answer through the broker in 10 s. Its own node, so with several workers one cannot answer for another |
| beat | the newest of `/tmp/celerybeat-schedule*` changed in the last 300 s | beat's loop stopped. Celery syncs the schedule at least every 180 s whether or not its sends reach Redis, so this says "the loop runs", not "checks are queued": that is the outside heartbeat's job |

The schedule is Python 3.14's `dbm.sqlite3`, in WAL mode: a sync writes `celerybeat-schedule-wal`, and the main
file changes only at a checkpoint. Measured on the stack: the WAL file was rewritten every 180 s while the main
file reached 427 s old, and a probe of the main file alone marked a working beat unhealthy after about 7 minutes.
Hence the newest of the files.

Rejected: no probe for the worker and beat (then `--wait` and `ps` say nothing about them), and a heartbeat file
written from Celery signals (new code for what the outside heartbeat will do better). `make up` waits at most
180 s (`--wait-timeout 180`).

### 3. Redis keeps its queue: AOF in a named volume

| Option | Gives | Costs |
| --- | --- | --- |
| As before (anonymous volume, hourly snapshot) | nothing to change | up to an hour of queue lost on a crash, all of it on `down` then `up` |
| Snapshots in a named volume | survives `down` | up to an hour lost on a crash |
| **Append-only file (`appendfsync everysec`) in the named volume `redisdata`** | about 1 s of queue lost on a crash at most; nothing lost on a restart, a recreate or `down` | a disk write per queue operation (a few hundred a second at most here); after a database restore the queue must be emptied, which `make restore-clear-redis` already does (docs/RESTORE.md, A6) |
| Two Redis instances, the queue persisted and the cache not | the cache could evict | a second service and URL, before where Pulse runs is known (a managed Redis may decide it) |

Eviction stays `noeviction`. The first `up` after this change starts on the new, empty volume: what the old
anonymous volume held is not carried over.

### 4. HTTPS ends at a proxy; Pulse gets one switch, `PULSE_HTTPS`

With `PULSE_HTTPS=true`: `SECURE_PROXY_SSL_HEADER` (X-Forwarded-Proto), `SECURE_SSL_REDIRECT` (except `/health`
and `/ready`, which Docker and monitors call directly over HTTP), `SECURE_HSTS_SECONDS = PULSE_HSTS_SECONDS`
(default one year, 0 to two years, `pulse.E015`) and `CSRF_COOKIE_SECURE`. Without it Django's defaults stay, for
development and CI over plain HTTP.

- One switch, not five variables: Pulse never ends TLS itself, so HTTPS always means "behind a proxy that sets
  X-Forwarded-Proto", and the five settings are only right together.
- HSTS without `includeSubDomains` or `preload`, and their warnings (`security.W005`, `security.W021`) silenced.
  On a shared domain, includeSubDomains forces HTTPS on every other subdomain for a year, and preload cannot be
  taken back. The host name is not known yet.
- The api is published on `127.0.0.1:8100` only. With `PULSE_HTTPS` Pulse believes `X-Forwarded-Proto`, and with
  `PULSE_NUM_PROXIES` above 0 `X-Forwarded-For`, so whoever reaches gunicorn directly could send both with values
  of their choosing. Docker-published ports bypass host firewalls such as ufw, so the address is the fence. A proxy
  on the host uses `127.0.0.1:8100`; one in a container joins `pulse_default` and uses `api:8000`.
- That fence holds only on Docker Engine 28.3.3 or later, the production floor. Before 28.0.0, machines on the
  host's network segment can reach ports published on `127.0.0.1` (Docker's port-publishing documentation); from
  28.2.0 to 28.3.2 a firewalld reload opens them again (CVE-2025-54388). For an engine that cannot be upgraded yet,
  the README gives the firewall rule Engine 28 applies itself. Development keeps Engine 25 as its floor.
- Nothing but the proxy joins Pulse's networks on a production host. `pulse-targets`, which `api` and `worker`
  join to reach monitored containers, gets nothing there: the production allow-list is empty, and any container on
  it would reach `api:8000`. Taking `api` off `pulse-targets` in production would need a production overlay, which
  waits for where Pulse runs.
- No proxy configuration is shipped, since which proxy is not decided. docs/DEPLOY.md "TLS in front of Pulse" says what any
  proxy must do and how to check it.

  > Replaced on 2026-12-14 by [ADR 0053](0053-deployment-artefact.md): Caddy is shipped, off by default, with
  > `compose.release.yaml` as the production overlay. Since 2026-12-28 none is shipped again (last amendment).

### 5. No email backend

Pulse sends no email (ADR 0040). The console backend is removed; Django's default (SMTP) is never called.
Rejected: silencing `mail.E001` (it would declare a development backend fit for production) and the dummy backend
(also `mail.E001`).

> Replaced on 2026-12-11 by [ADR 0045](0045-outgoing-email.md): Pulse sends email through the operator's relay.

### 6. The alert receiver has no default

`PULSE_WEBHOOK_URL` is required: without it api, worker and beat stop at start, naming it, instead of failing every
alert later against a `catcher` that is not there. Rejected: a system check that refuses `catcher` when `DEBUG` is
off (a rule tied to one host name, and tests, CI and the load test run with `DEBUG` off), and an empty default that
skips delivery (an alert behaviour change). Cost: a `.env` from before 2026-12-07 lacks the line. A new required
variable is a MINOR version while Pulse is 0.x.

> Replaced on 2026-12-14 by [ADR 0054](0054-delivery-per-destination.md): the variable is gone, alerts go to each organization's destinations.

### 7. catcher and flaky in the Compose profile `demo`

| Option | Gives | Costs |
| --- | --- | --- |
| **Profile `demo`** | one file; nothing starts them unless asked | a bare `docker compose up` needs `COMPOSE_PROFILES=demo`, which `.env.example` has |
| Move them into `compose.override.yaml` | development only, without a setting | they vanish from `-f compose.yaml` runs; demo services mixed into the file about the development build |
| A separate production compose file | what the review suggested | Compose cannot remove a service in an overlay, so the whole stack is duplicated |

The Makefile's development commands carry `--profile demo`, so `make up` and `make demo-ready` work with any
`.env`. `make down` on a release host also passes it, because Compose leaves a profile's containers running on a
`down` without it.

### 8. A production env template and `make deploy-check`

`.env.production.example` has every variable of `.env.example` (a test holds it), with the secrets and the receiver
blank (blank is unset, so nothing starts until each is set; `change-me` would start), `DEBUG` off, an empty
private-host allow-list (it is shared by every organization), `PULSE_HTTPS=true`, one proxy, no
`COMPOSE_PROFILES`, and `PULSE_VERSION=vX.Y.Z`, which fails naming the tag where a blank line would make every make
target run the development stack. `make deploy-check` runs `manage.py check --deploy --fail-level WARNING` in a new
api container before `make up`. CI's `compose` job starts that stack and runs the same check.

### Not decided here

Base images pinned by digest and kept current by Dependabot come with the supply-chain change (ADR 0043, in its
own pull request).

## Consequences

- A crashed process comes back; a stopped one stays stopped. A health check never restarts anything: an api that
  hangs without exiting stays up and shows `unhealthy`.
- A setting out of its bounds makes the process exit and restart in a loop; `up --wait` fails as soon as Compose
  sees the container unhealthy, and the logs show the `pulse.E0nn` line on each try.
- Redis now outlives `down`: after a restore, empty it (`make restore-clear-redis`). `down -v` removes it.
- `.env` needs `PULSE_WEBHOOK_URL`. The api answers only on the host's loopback.
- A request log line per api probe: 2,880 a day at one every 30 s.
- Two deploy checks are silenced (W005, W021).

## When to revisit

- **Where Pulse runs is decided.** On Kubernetes, the health checks become liveness (`/health`) and readiness
  (`/ready`) probes, the restart policies the orchestrator's, the Redis volume a managed Redis or a volume claim,
  and the template a secret store. Signal: the hosting decision.
- **Redis memory passes half the host's**, or a managed Redis is offered: split the queue from the cache.
- **Pulse has a host name of its own with nothing under it**: turn on `includeSubDomains`, and consider preload.
- **Pulse sends email** (password resets, invites): an email backend from the environment, and `mail.E001` passes
  on it.
- **The outside heartbeat is built**: it says whether checks are queued, which beat's probe cannot;
  beat's probe can then be replaced by it. Also when a Celery or Python upgrade changes the schedule's files:
  `tests/test_project_files.py` fails when a file of the schedule no longer starts with its name, and the probe
  must follow.
- **An unhealthy container that stays up becomes a real incident**: then restarts on health belong to the
  orchestrator, not to an autoheal container here.

## Amended 2026-12-14: the proxy and the production overlay ([ADR 0053](0053-deployment-artefact.md))

§4's two deferred items are built. `compose.release.yaml` takes `api` and `worker` off `pulse-targets` on a release
host and put `api` on `pulse_edge` beside the proxy, so nothing but a proxy on `pulse_edge` reaches `api:8000`
from outside Pulse there (a proxy in a container joins `pulse_edge`, not `pulse_default` as §4 said); it also sets memory limits and the
worker's concurrency. A TLS proxy is shipped, Caddy in profile `proxy`, off unless `.env` turns it on, with
`deploy/Caddyfile`; a proxy of the operator's own stays possible and docs/DEPLOY.md "TLS in front of Pulse" still says what it
must do. "When to revisit: where Pulse runs is decided" is ADR 0053's: Pulse does not decide it, and D1 there says
what changes on each platform.

> Since 2026-12-28 no proxy is shipped (last amendment). The overlay and `pulse_edge` stay.

## Amended 2026-12-14: the `deliveries` container ([ADR 0054](0054-delivery-per-destination.md))

A fifth service of the `pulse` image, `deliveries`, consumes the queue `deliveries` only, so checks never hold a
process an alert needs. It has `worker`'s probe, restart policy and a 145 s stop grace period (above an attempt's
hard limit at most, a mail's 135 s), stays on `pulse_default` (it sends nothing to a monitored target), and on a release
host gets a memory limit of its own, `PULSE_DELIVERIES_MEMORY` (768m). `make deployed`, the planned-stop check and
`make restore-clear-redis` list it with the other Pulse services.

## Amended 2026-12-14: no alert receiver to set (item 6)

`PULSE_WEBHOOK_URL` and `PULSE_WEBHOOK_SECRET` are no longer read: each organization's alerts go to its own
destinations ([ADR 0054](0054-delivery-per-destination.md)), so there is no operator receiver to require. Pulse
starts without them. `.env` keeps them one release after the upgrade, so the previous image still starts on a
rollback; the README's upgrade note says so.

## Amended 2026-12-17: `/ready/pipeline` is exempt from the HTTPS redirect

The self-watch ([ADR 0058](0058-readiness-and-pipeline-health.md)) is a monitor on `http://api:8000/ready/pipeline`,
checked by `worker` over plain HTTP inside the host. With `PULSE_HTTPS=true`, §4's redirect answered it `301` before
the endpoint ran, and checks never follow redirects (ADR 0015), so the monitor was `down` at every check on every
host behind a proxy.

| Option | Gives | Costs |
| --- | --- | --- |
| **Exempt `/ready/pipeline` as `/health` and `/ready` are** | the self-watch works the same in development and behind a proxy; one pattern in `SECURE_REDIRECT_EXEMPT` | a request that reaches `api` over plain HTTP on that exact path is answered rather than redirected (below) |
| Point the self-watch at `https://<pulse>/ready/pipeline` through the proxy | no change to Pulse | the check leaves the host and comes back through the proxy and the public name; `worker` needs that name on the allow-list, and a proxy outage then reads as a pipeline outage |
| Let checks follow a redirect to HTTPS | no exemption | weakens ADR 0015 (a redirect may name any host); `https://api:8000` has no TLS listener, so it fails anyway |

Chosen: the exemption, `^(health|ready|ready/pipeline)\Z`, exact paths only. What it costs: who can reach `api`
over plain HTTP is the host's loopback (`127.0.0.1:8100`) and the containers on `pulse_default` and `pulse_edge`.
From outside, the proxy answers plain HTTP itself with a redirect (the shipped Caddy, and docs/DEPLOY.md "TLS in front of Pulse"
requires the same of any other). Without the metrics token, the answer is only `{"status": "ok"}` or `"degraded"`.
With the token, the caller has already sent it in the clear, and the redirect would not have protected it.

**When to revisit:** when Pulse runs where its own checks cannot reach `api` over the internal network (another
platform, ADR 0053 D1). The self-watch would then go through the proxy over HTTPS, and the exemption can go. Also
when anything on `/ready/pipeline` without the token starts to answer more than its status.

## Amended 2026-12-28: no proxy is shipped ([ADR 0053](0053-deployment-artefact.md), D6 as amended 2026-12-28)

§4 stands as first written: Pulse ends no TLS, ships nothing that does, and says what must. The options, their costs and
when to revisit are in ADR 0053. What §4 did not know is one more duty of whatever stands in front: to take each request
and each answer whole, since two slow connections otherwise stop the api
([docs/DEPLOY.md, _What must stand in front of Pulse_](../DEPLOY.md#what-must-stand-in-front-of-pulse)).
