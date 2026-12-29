# Deploying Pulse

The operator's procedures: the first deployment, an upgrade, a planned stop, a
rollback, and the checks after each. Every command is typed on the host, as the
deploy account, in the checkout's directory, unless a step says otherwise.

## What Pulse ships and tests

Pulse ships two images per release, `pulse` (api, worker, deliveries, scheduler and beat) and
`pulse-backup` (the backup service), their digests in the release's file
`release-images.txt`, and the Compose files and `deploy/release` that run them by
those digests. What it
tests is Docker Compose on one Linux host with those images: CI's `compose` job
starts that stack on every pull request, with the memory
limits and the networks below. Pulse ships nothing that ends TLS: what must stand in front of it is in
_TLS in front of Pulse_, below. Where to run it (a VM, a cluster, a managed
container service) is the operator's choice; [ADR 0053](adr/0053-deployment-artefact.md)
lists what changes on other platforms.

### The two images

The repository's _Packages_ on GitHub are these two container images, in GitHub's
registry. They are Docker images, not Python packages. `<owner>` is the GitHub account
the repository is under:

| | `ghcr.io/<owner>/pulse` | `ghcr.io/<owner>/pulse-backup` |
|---|---|---|
| Holds | Pulse's code on `python:3.14-slim`: its Python packages from `requirements.txt` only (no development tools) and its static files; runs as the user `app` | the `postgres:16` image (its `pg_dump` and `pg_restore` match the server's major version), Python 3 (its standard library, and pytest for its tests), `openssh-client`, restic 0.20.0 and `backup.py`; runs as the user `postgres` (`make backup-export` and `backup-import` as `root`, to write and read a folder of the host). No Pulse code, no key and no password: at run time the `backup` service gets the database's login and `.env.backup`, which no other service reads |
| Runs as | `api` (gunicorn), `worker`, `deliveries`, `scheduler` and `beat`: one image, started with five commands | `backup`; most of the `make backup*` and `restore*` targets run in a one-off container of it |
| Built from | `Dockerfile`, its `runtime` stage. Its `dev` stage, which development runs, is never published | `backup/Dockerfile` |
| Tags | `v<version>`, such as `v0.3.0`: the git tag, which is `info.version` of `docs/openapi.yaml`. It never moves once written. A full release also moves `latest`, unless `latest` names a newer one; a pre-release such as `v0.3.0-rc.1` does not | the same tags, from the same release. Published from v0.3.0 on: v0.2.0 shipped `pulse` alone |

Each release builds both once, runs CI on those exact bytes, and only then tags
them (README, _Releases_). Its release page lists each image's digest under
_Images_, and attaches them as `release-images.txt`. On the host, `make verify-release`
checks the registry's images against that list before anything runs, and `make deployed`
prints the image and digest each service runs.

A tag names an index. The image itself (`linux/amd64`) and its attestation, which
holds the SBOM and provenance (`unknown/unknown`), are separate manifests inside it,
and the package's page on GitHub lists each of them as an **untagged version**, next
to the tag. Untagged does not mean unused: deleting one of those breaks pulling
that release, and so rolling back to it, or removes its SBOM and provenance. Before
deleting any untagged version, such as a failed release's candidates (README,
_Releases_), list the digests each tag needs, on any machine with Docker and `jq`:

```sh
docker buildx imagetools inspect ghcr.io/<owner>/pulse:v0.2.0 --raw | jq -r '.manifests[].digest'
```

`imagetools inspect --raw` prints the tag's index as the registry holds it, and `jq`
prints the digest of each manifest in it. Run it for every tag of both images
(`pulse` and `pulse-backup`, each `v<version>`), and delete only a version whose
digest no tag lists and which carries no tag itself.

A host always names its release: `PULSE_VERSION=v0.3.0` in `.env`. `make` and
`deploy/release` refuse `latest`, or anything else that is not a release's tag.
`PULSE_BACKUP_VERSION` is not a setting to tune: it exists only to roll back to
v0.2.0, which published no `pulse-backup` (_Rolling back_). Each image is pulled from where its
release published it, as its `release-images.txt` says, so moving the repository changes no
file (_To do at handover_). `PULSE_REGISTRY` names a mirror instead ([CONFIGURATION.md](CONFIGURATION.md)).

The images are not the only things named `pulse`: so are the product, the
repository, the Compose project (hence the networks `pulse_default` and
`pulse_edge`) and the database (`POSTGRES_DB`). Development's own containers,
`catcher`, `flaky`, `shop` and `mailpit`, are not part of a release: Pulse
publishes none of them.

### What runs on the host

From `compose.yaml` and `compose.release.yaml`:

| Service | Image | Memory limit (`.env`) | Networks |
|---|---|---|---|
| `api` | `pulse`, by digest | `PULSE_API_MEMORY`, 512m | `pulse_default`, `pulse_edge`; `127.0.0.1:8100` on the host |
| `worker` | `pulse`, by digest | `PULSE_WORKER_MEMORY`, 960m; `PULSE_WORKER_CONCURRENCY`, 4 | `pulse_default` |
| `deliveries` | `pulse`, by digest | `PULSE_DELIVERIES_MEMORY`, 768m; 4 processes | `pulse_default` |
| `scheduler` | `pulse`, by digest | `PULSE_SCHEDULER_MEMORY`, 256m; 1 process | `pulse_default` |
| `beat` | `pulse`, by digest | `PULSE_BEAT_MEMORY`, 192m | `pulse_default` |
| `backup` | `pulse-backup`, by digest | `PULSE_BACKUP_MEMORY`, 128m | `pulse_default` |
| `redis` | `redis`, by digest | `PULSE_REDIS_MEMORY`, 128m | `pulse_default` |
| `postgres` | `postgres`, by digest | none | `pulse_default` |

A container past its limit is killed and restarted; Postgres has none, so the
host's own out-of-memory killer never picks it first. The defaults are about
twice the peaks measured under load (ADR 0053). Which container was killed, and
what to raise: DEBUGGING.md, _A container was killed for its memory_.
`postgres` has 256 MB of shared memory (`shm_size`), taken from the host only as it
fills, about 40 KB per organization and 30 MB more during a dump: enough for some
4,900 organizations, or half as many while a restored copy is kept beside them
(ADR 0053, amended 2026-12-26).
How full it is: DEBUGGING.md, _Postgres's shared memory fills up_.

## The host

- Linux, amd64. 2 CPUs and 4 GB of memory hold the defaults above with Postgres
  beside them; disk for the database, seven days of dumps and at most 100 MB of
  logs for each of the 8 containers.
- Docker Engine 28.3.3 or later (`docker version --format '{{.Server.Version}}'`),
  with the Compose plugin of the same Docker release or newer (`docker compose version`).
  Why that engine: _TLS in front of Pulse_, below. The overlay's `!reset` and
  `!override` were tried on Compose 5.6.1 and on CI's runner.
- An account that runs Docker and owns the checkout and `.env` (the deploy
  account).
- `curl` (`curl --version`), and the checkout's `origin` is the repository the
  releases are published in: before anything runs, `deploy/release` reads the release's digests from that
  repository's releases over HTTPS (`git remote get-url origin` names it). A
  checkout of a fork or a mirror would read that repository's releases instead.
- Pulling the images: the packages each release's `release-images.txt` names,
  `ghcr.io/<owner>/pulse` and `ghcr.io/<owner>/pulse-backup`. Both are public, so
  pulling needs no login.
  Private ones (_To do at handover_) need one: log in once, as the deploy account, with a
  GitHub token that has the `read:packages` scope and no other (never the token
  that publishes):
  `docker login ghcr.io --username <GitHub account>`, then the token at the
  `Password:` prompt. Docker keeps it in `~/.docker/config.json`. Undo:
  `docker logout ghcr.io`. Images copied to a mirror: `PULSE_REGISTRY` in
  `.env` ([CONFIGURATION.md](CONFIGURATION.md)), the images copied with their tags, which the
  check reads.
- Outbound access to the monitored services, and the firewall rules of README,
  _Production network_, once that section exists. Until then this step is open:
  the host's firewall is the operator's to set.
- Rootful Docker with its iptables rules on (the default): the only kind Pulse is tried on.
- Something of yours in front of Pulse, always: Pulse never ends TLS itself, and clients must
  never reach it over plain HTTP from outside the host. It must do more than end TLS:
  _What must stand in front of Pulse_, below.

## First deployment

From nothing to a running release, `v0.3.0` standing for it.

1. `git clone --branch v0.3.0 https://github.com/<owner>/pulse.git pulse`, then
   `cd pulse`: the release's Compose files and `Makefile` (`--branch` takes a tag;
   git says it is in a detached HEAD). Undo: `cd ..`, then `rm -rf pulse`.
2. `cp .env.production.example .env`, then `chmod 600 .env`: the deploy account
   alone may read it; it holds every secret of the host. Undo: `rm .env`.
3. Fill in `.env`, each blank value, with the comments in it:
   - the four secrets, each generated with the line above it, and the relay's
     password; keep a copy of all five in your password manager, outside the host;
   - `PULSE_VERSION=v0.3.0`;
   - `DJANGO_ALLOWED_HOSTS`: your host name, next to `localhost`;
   - the mail relay (`PULSE_EMAIL_*`);
   - `PULSE_HSTS_SECONDS=3600` for the first hour (_TLS in front of Pulse_);
   - off-site copies of the backups, off until you set them up: `cp
     .env.backup.example .env.backup`, then `chmod 600 .env.backup`, fill in the
     storage you chose (README, _The off-site copy_; its password and login in your
     password manager too), and `make backup-offsite-init` once. Without
     `.env.backup` no copy leaves the host.
   Undo: edit the file again; `rm .env.backup` turns the copies off.
4. `make verify-release`: checks the release's images before anything runs, and
   records them (_Running one_, step 3, says how and what each failure means). It
   prints one `verified` line for `pulse` and one for `pulse-backup`. Nothing to
   undo.
5. `make deploy-check`: first refuses a `.env` or `.env.backup` other accounts can
   read (`.env has mode 644, so other accounts can read or change it: chmod 600
   .env`),
   then pulls the image and runs Django's deployment checklist in a one-off
   container. It prints `System check identified no issues (2 silenced).`.
   Nothing to undo.
6. `make up`: pulls every image, creates the database and migrates it
   (`migrate_all`), then starts every service and waits until each is healthy.
   Undo: `make down` (stops every container; the data stays in the volumes).
7. `make deployed`: the digest of each Pulse image, those step 4 verified (as in
   step 7 of _Running one_). Nothing to undo.
8. `make releases`: `public`, the template and no organization yet, each `ready`
   at the release. Nothing to undo.
9. The checks of _What must stand in front of Pulse_, below, each of them.
10. After an hour without surprises: `PULSE_HSTS_SECONDS=31536000` in `.env`, then
   `make up`. Undo: set it back and `make up` (a browser that saw the longer value
   keeps to HTTPS until it runs out).
11. The first account and its organization: `POST /signup` at your host name over
    HTTPS, as in README, _Quick start_, step 8. Once it has two monitors: check 2 of step 9.

Never prune the images of the release that runs, nor those of the one before it,
until the next upgrade has succeeded: a rollback reuses them when the registry
cannot be reached.

## TLS in front of Pulse

Pulse never ends TLS itself, and ships nothing that does
([ADR 0053](adr/0053-deployment-artefact.md), D6 as amended 2026-12-28). Something of yours stands in front of it,
called the proxy below, whatever it is: a reverse proxy, a load balancer, what your platform puts before a service.
`PULSE_HTTPS=true` tells Pulse to trust it ([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md)).

### What must stand in front of Pulse

| | The proxy must | Without it |
| --- | --- | --- |
| 1 | end TLS for Pulse's host name, and answer plain HTTP with a redirect to HTTPS, or not at all | passwords and tokens travel readable |
| 2 | pass on the `Host` the client sent | Pulse answers `400`, or its links name another host |
| 3 | set `X-Forwarded-Proto` to `https` itself, in place of any the client sent | Pulse redirects every request to itself, or believes the client |
| 4 | put the address the client connects from last in `X-Forwarded-For`, whatever the client sent | all clients share one rate limit, or each invents addresses and has none |
| 5 | be the only way to the api; of two proxies, the inner one takes connections from the outer one only | whoever gets past it is believed on 3 and 4 |
| 6 | take each request whole, headers and body, before it passes it to Pulse, and take Pulse's answer whole, however slowly the client reads it | two slow connections stop the API: _A known limit_, below |
| 7 | on the open internet, limit the connections it holds, in all and for one client address | the connections it takes in Pulse's place use up its own memory and disk |

It reaches the api at `127.0.0.1:8100` from the host, or at `api:8000` from a container on `pulse_edge`, the network
the release overlay gives the api for that and nothing else is on. The api is published on the host's loopback only: a
load balancer on another machine needs a second proxy, on the host or on `pulse_edge`, to pass on to.

nginx's defaults do 6 both ways (`proxy_request_buffering` and `proxy_buffering` are on); for anything else, look it
up: many proxies pass a body on as it arrives, or once a buffer smaller than the body is full.

The checks, one for each, with your host name in place of `pulse.example.com`, from a machine that is not the host.
They change nothing:

1. `curl --silent --output /dev/null --write-out '%{http_code} %{redirect_url}\n' http://pulse.example.com/health`
   prints `301` or `308` and `https://pulse.example.com/health`, or `000` where nothing answers plain HTTP. `200`: the
   proxy passes plain HTTP on to Pulse.
2. `curl --silent -H "Authorization: Bearer $TOKEN" 'https://pulse.example.com/t/acme/monitors/?limit=1' | python3 -c 'import json, sys; print(json.load(sys.stdin)["next"])'`,
   with the access token (`TOKEN`, from `/login`) of a member of an organization with two monitors or more, its slug
   in place of `acme`, prints a link that starts with `https://pulse.example.com/`. Before there is one, check 3's
   `200` says only that the name Pulse got is one of `DJANGO_ALLOWED_HOSTS`, and `localhost`, which a proxy may send by
   itself, is one too: come back to this check.
3. `curl --silent --show-error --head -H 'X-Forwarded-Proto: http' https://pulse.example.com/health` prints a `200`
   and a `strict-transport-security` line, with no certificate error. Without that line, the proxy sent no
   `X-Forwarded-Proto: https`, or left the client's in front of it.
4. `for i in 1 2 3 4 5 6; do curl --silent --output /dev/null --write-out '%{http_code} ' -H "X-Forwarded-For: 203.0.113.$i" -H 'Content-Type: application/json' -d "{\"email\":\"check$i@example.com\",\"password\":\"not-the-password\"}" https://pulse.example.com/login; done; echo`
   prints `401 401 401 401 401 429`: six failed logins, the sixth over the limit of 5 a minute for one address, though
   each named another. Six `401`: type it again, since the count starts anew each minute; if they stay, the invented
   addresses are believed, and `PULSE_NUM_PROXIES` is higher than the number of proxies that add an address. Then,
   within the same minute, the same command from a second machine with another public address prints `401` first.
   `429` there: Pulse sees both machines as one address, and `PULSE_NUM_PROXIES` is too low, or something before the
   proxy hides the client's address from it. No account is touched (the emails exist nowhere); each machine waits a
   minute to log in again.
5. `curl --silent --output /dev/null --write-out '%{http_code}\n' --max-time 5 http://pulse.example.com:8100/health`,
   with the Pulse host's own address in place of the name if the proxy runs elsewhere, prints `000`: nothing answers
   there. Any other number: the api is published to the outside. With two proxies, also
   `curl --silent --insecure --output /dev/null --write-out '%{http_code}\n' --max-time 5 --connect-to ::<the inner proxy's address>:<its port> https://pulse.example.com/health`
   (`http://` if it takes plain HTTP) prints `000` or its refusal. `200`: it takes connections from anyone.
6. `(head -c 65533 /dev/zero | tr '\0' ' '; sleep 5; echo '{}') | curl --no-progress-meter --output /dev/null --write-out '%{http_code} %{time_starttransfer}\n' -X POST -T . -H 'Expect:' -H 'Transfer-Encoding:' -H 'Content-Length: 65536' https://pulse.example.com/health`
   sends a body as long as the longest Pulse reads, its end 5 seconds late, to an address where Pulse answers `405`
   without reading it. `405` and `5` or a little more: the proxy waited for the whole request. Less: it did not, or only
   until a buffer was full. No command shows the other half, the answer: networks hold enough of it to hide the
   difference. Read it in the proxy's configuration or its documentation.
7. `curl --no-progress-meter --http1.1 --parallel --parallel-immediate --parallel-max 60 --output /dev/null --write-out '%{http_code}\n' 'https://pulse.example.com/health?[1-60]' | sort | uniq -c`,
   with a number above your limit for one address in place of both `60` (`curl` takes up to 300), prints some answers
   that are your proxy's refusal, not `200`. All `200`: type it once more; then no limit holds at that number.

Tried on 2026-12-28 and 29 (_Tried on_, below).

### A known limit

`api` runs two processes, each answering one request at a time and waiting for its client meanwhile
(`gunicorn.conf.py`). So two connections that send or read slowly, a bad network's too, stop the API for everyone,
until a process silent for 60 seconds is replaced, unless the proxy does 6. Checks and alerts do not go through `api`
and go on. v0.2.0 has the same limit. It is accepted before v1.0.0, and where the protection belongs is to be settled
for v1.0.0 ([ADR 0053](adr/0053-deployment-artefact.md), D6 as amended 2026-12-28). Until then, never let Pulse face the
open internet without 6. A higher `WEB_CONCURRENCY` only moves the number of connections.

### Only the proxy reaches the api

With `PULSE_HTTPS=true` Pulse believes the `X-Forwarded-Proto` it receives, and with `PULSE_NUM_PROXIES` above 0 the
`X-Forwarded-For`. So whoever else reaches gunicorn directly can claim HTTPS, and any
client address, which escapes the rate limits per address (SECURITY.md, _4_). Three
things keep it that way on a production host:

- Never publish the api on another address.
- Docker Engine 28.3.3 or later (`docker version --format '{{.Server.Version}}'`).
  Before 28.0.0, machines on the same network segment as the host (behind the same
  switch) can reach ports published on `127.0.0.1`
  ([Docker's note](https://docs.docker.com/engine/network/port-publishing/)). From
  28.2.0 to 28.3.2, a firewalld reload opens them again
  ([CVE-2025-54388](https://github.com/advisories/GHSA-x4rx-4gw3-53p4)). On an older
  engine that cannot be upgraded yet, drop packets to the loopback that arrive on any
  other interface. Typed on the host as root:
  `iptables -t raw -I PREROUTING ! -i lo -d 127.0.0.0/8 -j DROP` (`-t raw`: before
  Docker's rules; `-I`: first in the chain; `! -i lo`: not from the host itself;
  `-d 127.0.0.0/8`: to a loopback address). Check: `iptables -t raw -S PREROUTING`
  prints `-A PREROUTING -d 127.0.0.0/8 ! -i lo -j DROP`. Undo: the same line with `-D`
  in place of `-I`. It lasts until the next reboot unless the host's firewall tool saves
  it; upgrading is the lasting fix. The rule and its undo were tried in a container's own
  network, not on a host with an older engine.
- Nothing but the proxy and `api` joins `pulse_edge` (the release overlay puts `api`
  there), and nothing outside Pulse joins `pulse_default`. A proxy in a container
  joins `pulse_edge`. `pulse-targets`, for monitored containers on private addresses
  ([DEVELOPMENT.md, _Networking_](DEVELOPMENT.md#networking)), is development's: on a production host `compose.release.yaml`
  takes `api` and `worker` off it, so a container there cannot reach `api:8000`.

What `PULSE_HTTPS=true` does in Pulse: a request that did not come through HTTPS
(no `X-Forwarded-Proto: https`) is answered `301` to the same URL in `https://`,
before anything else, except `/health`, `/ready` and `/ready/pipeline`, which
Docker's health check, monitors and Pulse's self-watch call directly over HTTP.
Answers over HTTPS carry `Strict-Transport-Security: max-age=<PULSE_HSTS_SECONDS>`,
the links Pulse builds (pagination's `next` and `previous`) start with `https://`,
and the CSRF cookie is sent over HTTPS only.

### Turning it on

The first time, on the production host, in the repository's root folder:

1. In `.env`: `PULSE_HTTPS=true`, `PULSE_HSTS_SECONDS=3600` (an hour, while you
   check), `PULSE_NUM_PROXIES=1` (`2` when two stand in front of Pulse and each adds an address to
   `X-Forwarded-For`, such as a CDN before your proxy, which then takes connections from the CDN only),
   and the host name in `DJANGO_ALLOWED_HOSTS`, next to `localhost`
   (`DJANGO_ALLOWED_HOSTS=pulse.example.com,localhost`).
   **Undo: `PULSE_HTTPS=false` in `.env`, then `make up`.**
2. `make deploy-check`: prints `System check identified no issues (2 silenced).`
3. `make up`. **Undo: as in step 1.**
4. The checks below, and those of _What must stand in front of Pulse_, above. Then `PULSE_HSTS_SECONDS=31536000` in `.env`, and `make up`.
   **Undo: set it back and `make up`; a browser that saw the longer value keeps to
   HTTPS until it runs out.** That is why it starts at an hour: HSTS cannot be taken
   back from browsers that saw it.

The checks, typed on the production host, with your host name in place of
`pulse.example.com` and an organization's slug in place of `acme`. They talk to the
api directly and send what the proxy would:

```bash
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: pulse.example.com' http://localhost:8100/t/acme/status
curl -sI -H 'Host: pulse.example.com' -H 'X-Forwarded-Proto: https' http://localhost:8100/health | grep -i strict-transport-security
```

The first prints `301 https://pulse.example.com/t/acme/status`: Pulse redirects what
did not come through HTTPS. The second prints
`Strict-Transport-Security: max-age=3600` (the value of `PULSE_HSTS_SECONDS`).

### A proxy in a container on the same host

It joins `pulse_edge` (`docker network connect pulse_edge <its container>`, or that network as `external` in its own
Compose file) and reaches `api:8000`, never Postgres or Redis. Publish its ports on IPv4 only, and give the host name an
A record and no AAAA record: Docker hands an IPv6 connection to a published port through its userland proxy, so your
proxy would see Docker's gateway as every such client's address, and they would share one rate limit. The same happens
over IPv4 with rootless Docker's default port driver or a daemon with `"iptables": false`. Check 4's second machine
shows it. `make down` leaves the network in place while your container is on it (`Resource is still in use`), and the
next `make up` uses it again.

## Running one

A release migrates first and changes the code after: the version that runs keeps
serving and checking while the new version's `migrate_all` moves every schema, and
only then are `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup` replaced. Every release's migrations work
with the version before it ([ADR 0041](adr/0041-releases-that-stay-compatible.md));
CI's `compat` job runs the previous release on the new schema to prove it. A
release whose migration cannot work that way says so in its preflight, and runs as
_A planned stop_, below.

Install releases in turn, none skipped, planned stops included: CI proves each
release against the one before it only, so going from v0.2.0 straight to v0.4.0
would run v0.4.0's migrations under v0.2.0, untested. `migrate_all` (so `make
preflight` and `make up`) refuses it before changing anything, when a schema's
newest release (`public`, the template, an organization) is older than the one
this release was proven against:
`A schema of this database holds release 0.2.0's migrations at most, and 0.4.0 was proven against 0.3.0 only: install 0.3.0 first, or run it again if it stopped partway`.
So a v0.3.0 whose `migrate_all` stopped partway is finished by running v0.3.0
again, not by going on to v0.4.0.
A release withdrawn after a rollback (_Rolling back_) is not one to install: the
release after it is proven against the one that runs.

`compose.release.yaml` replaces the `build:` of `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup`
with the published images, `<image>:<tag>@<digest>`, each image's name and digest
as the release's `release-images.txt` lists them (step 3): nothing of Pulse's is built
on the host, `--build` builds nothing, and Docker runs those bytes whatever the tag
names later. `PULSE_REGISTRY` in `.env` names a mirror for both
(`registry.example.com/pulse-team`, without a trailing `/`), once the images are
copied there. `catcher`, `flaky` and `mailpit` are test tools in the `demo`
profile, which a production `.env` does not have: they are neither built nor
started.
The checkout gives the Compose files and the `Makefile`, so it is the tag
`PULSE_VERSION` names (`git checkout v0.3.0`), or newer. A host on v0.2.0 keeps
the v0.2.0 checkout: from a newer one, `backup` pulls `pulse-backup:v0.2.0`, which
was never published, and the pull fails.
`PULSE_VERSION` lives in `.env`, so every make target, from any shell (a new login,
`sudo`), runs the same release (README, _Shortcuts_). A `PULSE_VERSION` exported in
the shell wins over `.env`: `unset PULSE_VERSION PULSE_BACKUP_VERSION` before these
steps if you ever exported them. `sed -i` below edits `.env` in place and keeps its
mode. Type each step in the checkout's directory, on the host.

A production host's `.env` starts from the production template
(`cp .env.production.example .env`, then every blank value filled in, and
`PULSE_VERSION` set to the tag), and Pulse is reached through a TLS proxy (_TLS in front
of Pulse_). Use `make` with `PULSE_VERSION` set, or type `deploy/release compose`
where you would type `docker compose`: it names both files and passes the verified
digests. A bare `docker compose up` merges `compose.override.yaml`, the development
build under `runserver`, and `docker compose -f compose.yaml -f compose.release.yaml`
refuses to start without the names and digests (`required variable PULSE_IMAGE is
missing a value`).

Read the upgrade notes of the release you leave first: the release page's _Before
upgrading_, which is also `docs/upgrade/from-v<the version that runs>.md` in the
new release's checkout ([from-v0.2.0.md](upgrade/from-v0.2.0.md) for v0.3.0). What
they ask of `.env` is done in step 2, before step 4 checks it.

Before step 1, with the version that runs: `make backup`. It waits for a dump that is
running, takes a new one and prints `dump <file> written`, so there is a dump from just
before the migrations, and none runs during the next steps. Not in the last minutes before
a dump's start time (step 6). Nothing to undo.

1. `git fetch --tags origin`, then `git checkout v0.3.0`: the release's Compose
   files and `Makefile` (`v0.3.0` stands for the version to run). Undo:
   `git checkout <the version that runs>`.
2. `sed -i 's/^PULSE_VERSION=.*/PULSE_VERSION=v0.3.0/' .env`: the version to run, in `.env`. Every
   `make` target then uses `compose.release.yaml` and that image. After a rollback
   to v0.2.0, also `sed -i '/^PULSE_BACKUP_VERSION=/d' .env`, so `backup` follows
   the release again. Undo: the same lines with the version that runs (and
   `echo 'PULSE_BACKUP_VERSION=<its value>' >> .env` if you removed it).
   From v0.2.0 to v0.3.0, also
   `sed -i '/^PULSE_WEBHOOK_TIMEOUT_S=/d; /^PULSE_ALERT_MAX_ATTEMPTS=/d' .env`:
   v0.3.0 reads neither, and each left in `.env` is a warning (`pulse.W002`,
   `pulse.W003`) that fails step 3. Keep `PULSE_WEBHOOK_URL` and
   `PULSE_WEBHOOK_SECRET`: v0.2.0 needs them to start on a rollback, while it reads
   the two removed ones with a default of 5 each. Undo (only for a rollback, and
   only if they held other values than 5):
   `echo 'PULSE_WEBHOOK_TIMEOUT_S=<its value>' >> .env` and
   `echo 'PULSE_ALERT_MAX_ATTEMPTS=<its value>' >> .env`.
3. `make verify-release`: the new version's images, checked before anything runs.
   It reads the file `release-images.txt` of the release `PULSE_VERSION` names,
   from the repository the checkout was cloned from, pulls `pulse` and
   `pulse-backup` by the digests it lists, checks that the registry's tags name
   the same images, and records them in `.release-images` (the folder's own
   file, in `.gitignore`). Every target below runs exactly those, by digest. It
   prints one line per image,
   `pulse v0.3.0: sha256:… verified (release metadata and registry tag agree)`.
   Each target below would run the check itself first; typing it here stops the
   upgrade before anything else is touched. Otherwise it exits 1 with one line
   naming the image, the version and the cause, ending
   `not upgrading; nothing was started or migrated`, and the running version
   keeps serving:
   - `its release-images.txt cannot be read: check the network, or that v0.3.0 is
     a published release`: GitHub could not be reached, or the tag has no
     published release; try again later, or check the version in `.env`;
   - `the registry's tag … names another image than the release published`, or
     `… cannot be pulled: check the network, or tell whoever cuts releases`: the
     registry no longer holds what CI tested; do not upgrade;
   - `is not v0.3.0's`, `has no line for it`, or `names no pulse image for it`:
     the release's file is wrong; tell whoever cuts releases.

   It starts, stops and migrates nothing, and never writes `.env`. Nothing to
   undo. After a refusal, every `make` target refuses the same way, `make backup`
   and `make logs` included, while `.env` names the new version: before anything
   else, undo step 2, then step 1 (their _Undo_), and the version that runs is
   driven by `make` again.
4. `make deploy-check`: `.env`'s mode, then Django's deployment checklist, in a one-off container of
   the new image (`--no-deps`, so nothing else starts). It prints
   `System check identified no issues (2 silenced).` when `.env` is fit for
   production. From v0.2.0 to v0.3.0, with `PULSE_WEBHOOK_URL` kept in `.env` as
   step 2 and the upgrade notes ask, it shows the information `pulse.I001` (the URL
   is no longer read) and ends `System check identified 1 issue (2 silenced).`:
   that passes too. Nothing to undo.
5. `make preflight`: in a one-off container of the new image (`run --rm`), while
   the running version stays up, `migrate_all --preflight` reads every
   organization and changes no data. When the release changes `postgres` or
   `redis` in the Compose files (a new image, a new limit), this first command
   also recreates them, on their volumes: for a few seconds the running version
   answers some requests with a 500 and may lose a check or an alert, then goes on
   (from v0.2.0 to v0.3.0, both; the upgrade notes say what is lost). A backup's
   dump that is running ends there too, and is tried again 15 minutes later. Pick the
   moment as you would for step 6. It prints
   `Nothing to refuse in <n> organizations.`; or it lists each monitor a
   migration of the new version would refuse and ends with an error (stop there:
   README's _Troubleshooting_ says what to do with each monitor); or it ends with
   `this version needs a planned stop` and the migrations that need it (stop
   there: _A planned stop_). Undo, only if `postgres` or `redis` was recreated and
   you stay on the version that runs: step 2's undo, then step 1's; the next
   `make up` puts them back on that version's images, with the same interruption.
6. `make up`: `migrate_all` in a one-off container of the new image migrates
   `public`, the template and every organization while the running version serves
   them, then `up -d --build --wait` replaces `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup`
   with the new images, one by one, and waits for each to be healthy. Requests to the API fail while
   `api` is replaced, for about 5 s, and for up to 30 s more while a slow request finishes. Checks
   pause while `worker` is replaced: the old one finishes the checks it is running, up to 80 s, and
   starts no other, so monitors with a short interval miss some. Not while a backup's dump runs, which
   makes `migrate_all` stop as below: dumps start at 02:00 UTC and then every
   `PULSE_BACKUP_INTERVAL_HOURS`, 15 minutes after one that failed, and when `backup` starts after a failed or
   missed one; `make logs SERVICE=backup` shows `dump <file> written` when one of these is over (Ctrl+C leaves
   the log), and `make backup` waits for it. Undo: _Rolling back_.
7. `make deployed`: for `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup`, the image each runs
   and its digest in the registry
   (`api: ghcr.io/<owner>/pulse:v0.3.0@sha256:… ghcr.io/<owner>/pulse@sha256:…`).
   Each digest is the one step 3 verified for that image, as `.release-images`
   records it, since Compose runs them by digest. A different one means a
   container was started some other way: `make up` again. It changes nothing.
   Nothing to undo.
8. `make releases`: every schema should be `ready` at the new version; it ends
   with an error naming how many are not. Nothing to undo.

`migrate_all` runs the preflight's checks again before it moves any schema, so a
skipped preflight changes nothing either: `make up` stops at the same list. A
`migrate_all` that stops halfway (a lock it waited more than 5 s for, an error)
prints which schema failed, logs it at ERROR (`schema not migrated`, with the
organization's slug and public id, or the schema for `public` and the template), and `make up` stops before replacing anything: the running version keeps
serving the schemas migrated so far, which it supports. That schema stays
`migrating` in `make releases`. Fix the cause and run `make up` again: it applies
what is left. One `migrate_all` runs at a time from the template on: a second one
started meanwhile stops before the template with
`Another migrate_all is running on this database`.

If every run says so but none is running (its host or container went away without
closing its connection, and Postgres keeps the lock until TCP gives up on it), end
the session that holds the lock. Type each step on the host, in the checkout the
stack runs from; steps 2 and 3 at the psql prompt step 1 opens:

1. `make psql` opens psql on Pulse's database in the `postgres` container. Undo:
   `\q`.
2. `SELECT l.pid, a.datname, l.granted, a.client_addr, a.application_name, now() - a.backend_start AS connected_for FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE l.locktype = 'advisory' AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) AND l.classid = 0 AND l.objid = 7011986 AND l.objsubid = 1 AND l.granted;`
   lists the session holding the run lock in this database only: `7011986` is
   `MIGRATE_ALL_LOCK` in `orgs/management/commands/migrate_all.py`, held as one key
   (`classid = 0`, `objsubid = 1`), and `granted` leaves out a run waiting for it.
   It shows the process id, the database, the client's address and name, and how
   long the session has been connected; a run connects it just before taking the
   lock, so that is about how long the lock has been held. Check that no
   `migrate_all` from that address is still running. Changes nothing.
3. `SELECT pg_terminate_backend(pid) FROM pg_locks WHERE pid = <pid> AND locktype = 'advisory' AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) AND classid = 0 AND objid = 7011986 AND objsubid = 1 AND granted;`
   with `<pid>` the number step 2 printed: it ends that session only, and only if
   it still holds the run lock here; it prints `t`. No row means that session no
   longer holds it: run step 2 again. No undo: the session belonged to a run that
   had already stopped (a run whose session is ended stops before marking anything
   more `ready`). Then `\q`, and `make up` again.

Signups go on during a release. A new organization is a copy of the template, and
Pulse copies one that its own release, or the release after it, finished
migrating. While the template is being migrated, after a run that stopped in it,
or when it is more than one release ahead, signups answer 503 and the api logs
`organization not created` with the reason, until `migrate_all` finishes it
([ADR 0041](adr/0041-releases-that-stay-compatible.md)).

If `make up` fails after migrating because `api`, `worker`, `deliveries`, `scheduler` or `beat` exited, a
setting in `.env` is probably out of its bounds: read the message with
`deploy/release compose logs {api|worker|deliveries|scheduler|beat}`
(one of the five), fix `.env`, and run `make up` again (README, _Troubleshooting_); or
roll back.

A database's first version with organizations, a new one included, takes other
steps: _First install, or upgrading from v0.1.0_, below.

The first release with `pulse-backup` (v0.3.0) on a host that built `backup` from
the checkout: `make up` pulls `pulse-backup` and recreates `backup` from it. The
volume `backups`, with every dump, is kept.

Both packages are public, so pulling `pulse-backup` needs no login (_The host_
says what to do if they are made private).

## A planned stop

A migration that cannot work with the version before it (a table rewritten, a
column dropped in one release) is listed in `PLANNED_STOPS`
(`orgs/management/commands/migrate_all.py`) with its reason, and its release
notes say so. Its preflight ends with
`migrate_all would migrate nothing: this version needs a planned stop` and one
line per migration. Announce the stop to clients first: for its length, no check
runs, and the API and the status pages do not answer.

1. `git fetch --tags origin`, then `git checkout v0.3.0`, then
   `sed -i 's/^PULSE_VERSION=.*/PULSE_VERSION=v0.3.0/' .env`: the version to run, as in _Running one_,
   steps 1 and 2. Undo: `git checkout <the version that runs>`, then the `sed` line
   with that version.
2. `make verify-release`: the new version's images, checked and recorded as in
   _Running one_, step 3, before the stop. Nothing to undo. After a refusal, undo
   step 1 before any other `make` target.
3. `make preflight`: lists the migrations that need the stop, with their reasons,
   and changes no data; `postgres` and `redis` may restart, as in _Running one_,
   step 5. Nothing to undo.
4. `make down`: stops every container; the data stays. Undo, before the next step:
   `git checkout <the version that ran>`, the `sed` line with that version, then
   `make up`.
5. `make up`: `migrate_all` checks that no other client is connected to the
   database (it names any it finds, and changes nothing), prints
   `Planned stop: <migration>: <reason>` for each, migrates, and the new version
   starts. Undo: that migration's own steps in its release's notes, or a restore
   from before (docs/RESTORE.md).

`migrate_all` sees only processes that hold a connection at that moment: a process
between two requests holds none. `make down` is what stops them; the check only
backs it up.

## Rolling back

The version before runs on the newer schema, so going back is running it again.

**It also runs without the protections added since.** Back to v0.2.0, anyone can sign up
whatever `PULSE_SIGNUP` says, a password alone logs in an owner or admin who set up a second
factor, and addresses refused since are checked again. Read
[Rolling back to v0.2.0 takes protections away](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away)
before you decide, and do its steps before step 1.

1. `sed -i 's/^PULSE_VERSION=.*/PULSE_VERSION=<the previous release>/' .env`: its
   `migrate_all` finds nothing to apply (Django ignores the newer migrations it
   does not know). The checkout stays the newer release's. Undo: the same line
   with the newer release. Back to v0.2.0, which published no `pulse-backup`, also
   `echo 'PULSE_BACKUP_VERSION=<the newer release>' >> .env`: the backup image to
   run is the one of the release that migrated the database, and the newer
   release's migrations stay. Undo: `sed -i '/^PULSE_BACKUP_VERSION=/d' .env`.
2. `make verify-release`, when GitHub can be reached: the previous release's
   images checked again, as in _Running one_, step 3. Back to v0.2.0, which has no
   `release-images.txt`, `pulse`'s digest is the one
   `deploy/releases-without-metadata.txt` holds, and `pulse-backup`'s comes from
   the newer release. Without the network, skip it: the next step runs the
   digests recorded when that release last ran on this host, and stops with
   `cannot be read` on a host that never ran it. Nothing to undo.
3. `make up`: replaces `api`, `worker`, `deliveries`, `scheduler`, `beat` and `backup` with the previous
   images; requests to the API fail and checks pause meanwhile, for as long as in _Running one_, step 6. Back to v0.2.0, from before the `scheduler` container, the
   checkout's `compose.yaml` still starts it with the previous image:
   that release's beat queues the tick on the default queue, so `worker` runs it and
   `scheduler` waits, idle. Data
   the newer version wrote stays, and the previous version reads what it knows of
   it. Signups keep working: a template a newer release migrated is cloned with
   its records ([ADR 0026](adr/0026-schema-per-tenant.md), amended
   2026-12-10). Undo: `sed -i 's/^PULSE_VERSION=.*/PULSE_VERSION=<the newer release>/' .env`, then
   `make up`.
4. `make releases`: every schema `ready` at the previous release, each line ending
   `newest <the newer release>`, since the newer migrations stay. Nothing to undo.
5. Withdraw the newer release, on a branch of `main`, so CI compares the next
   release with the one that runs (`.github/compat_baseline.py`):

   ```bash
   git switch --create chore/withdraw-v0.3.0 origin/main
   echo "v0.3.0  # rolled back on 2027-01-12: checks stopped in acme" >> .github/withdrawn_releases.txt
   git commit --message "chore: withdraw v0.3.0" .github/withdrawn_releases.txt
   git push --set-upstream origin chore/withdraw-v0.3.0
   ```

   (`v0.3.0` stands for the newer release, after `#` the date and why.) Open a pull
   request from it; once merged, every pull request is compared with the release
   before. Undo: a pull request that removes the line.

One release back at a time, newest first: a release's schema is promised to work
with the release before it, not older ones. A second rollback in a row leaves the
template holding migrations the older code was never proven against: signups
answer 503 (`make releases` shows which release is newest). Past one release, restore a dump from
before (docs/RESTORE.md). A version with organizations cannot go back to v0.1.0:
its monitors are in `public`.

## First install, or upgrading from v0.1.0

A database's first migration to a version with organizations differs from
_Running one_:

- That migration includes `orgs.0006`, which refuses while any other process is
  connected to the database, even an empty one. So it runs with everything
  stopped, in a one-off container.
- v0.1.0 keeps its monitors and accounts in `public`, and nothing moves them into
  an organization. `migrate_all` refuses such a database and changes nothing:
  `This database is from before organizations (public.monitors exists)`. Keep
  v0.1.0 on it, or recreate it, which deletes its data: every person signs up
  again, with their organization.

```bash
export PULSE_VERSION=v0.3.0
deploy/release verify
deploy/release compose down
deploy/release compose run --rm api python manage.py migrate_all
deploy/release compose up -d --build --wait
```

`v0.3.0` stands for the version being installed. `deploy/release verify` checks
and records its images as `make verify-release` does (_Running one_, step 3), and
pulls them; `deploy/release compose` runs `docker compose -f compose.yaml -f
compose.release.yaml` on them. A checkout of v0.2.0 has no `deploy/release`: there
the four lines after `export` are
`docker compose -f compose.yaml -f compose.release.yaml pull api worker deliveries scheduler beat backup`,
then the same `docker compose -f compose.yaml -f compose.release.yaml` with `down`,
`run --rm api python manage.py migrate_all` and `up -d --build --wait`. The backup image must be the
one of the release that migrated the database: v0.2.0 published none, so a first
install of v0.2.0 is typed in a checkout of the tag v0.2.0 (`git checkout v0.2.0`),
whose `compose.release.yaml` builds `backup` from that checkout. A newer
`pulse-backup` on a database only v0.2.0 migrated fails the restore of one
organization (it records the restore in `public.operator_events`, a table v0.2.0
does not have). On a v0.1.0 database, recreate it
by running `down -v` instead of `down` in the third line; that deletes its data.
`down` alone keeps the data: undo it, before `migrate_all` has run, with
`PULSE_VERSION` set back to the version that ran and the `up -d --build --wait` line. A
`migrate_all` that stops prints which schema failed; fix the cause and run it again.

After the upgrade, every person logs in once more: tokens from before sessions
have no `sid` and answer 401. A `.env` copied from an older `.env.example` sets
`PULSE_JWT_TTL_SECONDS=3600`; set it to `900`, or delete the line, for access
tokens of 15 minutes.

Upgrading to v0.2.0 from a host set up before the production defaults
([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md)):

- `.env` needs `PULSE_WEBHOOK_URL`, your alert receiver: without it nothing starts.
  Compare `.env` with `.env.production.example` for the other new lines
  (`PULSE_HTTPS`, `PULSE_HSTS_SECONDS`).
- Redis moves to the named volume `redisdata`. The first `up` starts it empty: the
  alerts queued or retrying at that moment stay `pending`. Upgrade with no incident
  open, or look at pending alerts afterwards.
- The api answers on `127.0.0.1:8100` only. Anything that reached it from another
  machine goes through the TLS proxy now (_TLS in front of Pulse_).
- `catcher` and `flaky` from before keep running, outside the `demo` profile. Remove
  them once, on the host, in the repository's root folder:

  ```bash
  deploy/release compose --profile demo rm --stop --force catcher flaky
  ```

  `deploy/release compose` is `docker compose -f compose.yaml -f compose.release.yaml`
  on the release's verified digests; `--profile demo` lets Compose see the two services, `rm --stop --force` stops and
  removes their containers without asking. Nothing else is touched. Undo: none
  needed; a production host does not run them.

## To do at handover

Run once on acksession's staging host, by whoever will run production, following
this file alone, with each step timed:

1. _First deployment_ of a release A.
2. _Running one_: the upgrade to the next release B, which carries at least one
   migration.
3. _Rolling back_ to A.

Write the host, the date, the two releases and the times in _Tried on_. Until it
is done, nobody has deployed Pulse from this file on a fresh machine: that is a
known limit (ADR 0053).

Moving the repository to another account changes no file: each release's
`release-images.txt` names where its images are, so releases published before the
move keep pulling from the old account's packages and later ones from the new.

1. Transfer the repository on GitHub. Git, web and release-download URLs redirect
   to the new account until a repository is created at the old location.
   Undo: the new account transfers it back.
2. On each host, in the checkout, before the old account is renamed or deleted:
   `git remote set-url origin https://github.com/<new owner>/pulse.git`. Once the
   old name is free anyone can claim it, and a `pulse` repository under it would
   serve the release records of a host still on the old `origin`.
   Undo: `git remote set-url origin https://github.com/<old owner>/pulse.git`.
3. Once `deploy/release` can send a token, make the repository private. It cannot
   yet: it reads a release's files without a login, so a private repository stops
   every upgrade. Until then the repository and the packages stay public.
   Undo: make the repository public again.
   The next release publishes new packages under the new account. Check on each
   one's page on GitHub that it is private; each host then logs in before it
   upgrades (_The host_). Undo: `docker logout ghcr.io` on the host.
4. Last, the old account's owner deletes its packages, `pulse` and `pulse-backup`:
   they are public, and GitHub cannot make them private (nor delete one with a
   version over 5,000 downloads: its Support has to be asked). Only once every host runs
   images of the new names (`make deployed` shows each service's), and so a release
   exists there (CI's `compat` drill and the weekly scan pull the last one). Until
   then hosts and CI pull the old ones without a login. Afterwards no host can pull a release
   published there, to install it or to roll back to it. Undo: GitHub restores a
   deleted package within 30 days, while its name is not taken again.

## Tried on

| Date | Where | What | Times |
|---|---|---|---|
| 2026-12-14 | The developer's machine, Compose 5.6.1, a Compose project of its own, images built from the branch under the overlay's names, ports moved | _The proxy check_ (of the proxy shipped then) steps 1 to 3 with `PULSE_PROXY_TLS=internal`, and step 4's first machine (the second machine not tried); `deploy-check`'s mode refusal; memory limits, worker concurrency and networks; the proxy reaching only `api`; the stack migrated and started from the overlay, healthy; the `sed` and `echo` edits of `.env` on a copy (mode kept); `git clone --branch` on a tag | not timed |
| 2026-12-15 | GitHub Actions, the release workflow started by hand on `main` at 5e8a79f (run 49432583367) | A rehearsal (README, _Releases_): `version`, `build` and every `ci` job green on the two candidate images, `promote` and the weekly scan skipped; tags, release pages and `pulse:latest` unchanged; both packages readable without a login; five of the six candidate versions deleted, GitHub refusing the last `pulse-backup` one | not timed |
| 2026-12-18 | The developer's machine, Docker 29.9.2 (containerd image store), Compose 5.6.1, a Compose project of its own with its api and Postgres ports moved; `registry:2` on `localhost:5055` holding `pulse` and `pulse-backup` built from the branch as v0.3.0 and the real v0.2.0 copied in by digest (`imagetools create --tag`); `release-images.txt` written by `.github/release_notes.py` and served through a `curl` shim; `PULSE_REGISTRY=localhost:5055` | Refused before any Compose call, nothing created or recorded: no asset, a wrong digest in it, the registry's tag moved to another image; a bare `docker compose -f compose.yaml -f compose.release.yaml` refused at interpolation. Then _Running one_ steps 3 to 8 (`verify-release`, `deploy-check`, `preflight`, `up`, `deployed` naming the verified digests, `releases`); `make up` again with the asset unreachable (no request: recorded); the images removed, then pulled again by digest; the hand commands of DEBUGGING.md and RESTORE.md, the latter's `config \| jq` check on a host with no record (the `verified` lines on stderr, `jq` reading Compose's output alone); _Rolling back_ steps 1 to 4 to v0.2.0 (its committed digest, `pulse-backup` v0.3.0's; schemas `0.2.0, ready, newest 0.3.0`), which needed `PULSE_WEBHOOK_URL` and `PULSE_WEBHOOK_SECRET` in `.env`, as _Running one_, step 2 says to keep, and its undo | `verify-release` 5 s, `deploy-check` 2 s, `preflight` 7 s, `up` 17 s, the rollback's `up` 13 s |
| 2026-12-28 | The developer's machine, Docker 29.9.2, a Compose project of its own, the real v0.2.0 and images built from the branch; `docker compose` typed in place of `make` and `deploy/release` | How long an upgrade from v0.2.0 and a rollback to it stop things. Checks: 10 monitors every 10 s, 2 every 30 s, the longest time between two checks of a 10 s one. API: `/health` asked every 0.1 s, the longest time between two answers. The steps of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away) with the proxy shipped then, and `make backup` during a dump, which it waited for | Checks: 17 to 20 s with no slow check (2 upgrades, 3 rollbacks), 34 to 36 s with two of 20 s under way (2 and 2). API: 3.8 to 6.4 s with no slow request (2 upgrades, 1 rollback), 26.7 to 27.8 s with a "check now" of 25 s under way (1 upgrade, 2 rollbacks) |
| 2026-12-28 | The same machine, a Compose project of its own with its ports moved, the real v0.2.0 and an image built from the branch; nginx 1.31 of its own on `pulse_edge` as the proxy | The checks of _What must stand in front of Pulse_, from the same machine; not 4's second machine, and 2 only on an organization without monitors, where it prints `None`. Check 7 with a limit of 20 connections for one address: 7 and 29 of 60 refused. The refusals of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away), by name as they were then, placed on the running new version, checked, then the switch to v0.2.0 and back: `/signup` asked every 0.2 s during the switch answered 403 all 77 times; on v0.2.0 the two spellings of each address were refused, and `/health` and another organization's status page answered 200; with the refusals taken away, 405 on the new version. HAProxy 3.2 with a rule on the address as sent refused `/signup` and let `/%73ignup` through. With the proxy stopped, 000 from outside and 200 on the loopback | not timed |
| 2026-12-28 | The same machine, a Compose project of its own with its ports moved, the real v0.2.0 and images built from the branch as v0.3.0 in a `registry:2`; `deploy/release compose` as printed, its record of verified digests written by hand | The steps of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away) as they were with the proxy shipped then, typed in one go, 1 to 4, then _Rolling back_ steps 1, 3 and 4 (the commands behind `make`), their undo and step 5: an active and a deleted organization, each with a monitor on Azure's address and one whose host does not resolve. All four were listed and deleted, the second organization restored by its owner for it; v0.2.0 checked none of them; sign-up, logins and the deleted organization answered 403, 403 and an empty 404, and as before after step 5; a deleted monitor was restored | not timed |
| 2026-12-29 | The same machine, the real v0.2.0 and an image built from the branch, each as `api` alone with its own Postgres and Redis; nginx 1.28 and 1.31 and HAProxy 3.2 in front, over TLS | Check 6, by HTTP/1.1 and HTTP/2 with curl 8.11.1 and 8.24.0: 5 s or more on nginx with its defaults and on HAProxy with `http-buffer-request` and a buffer of 128 KB; under 0.1 s on nginx with buffering off (1.28 waits only for a body without a length), on HAProxy with its defaults, and with `http-buffer-request` and its usual 16 KB. Check 2 on two monitors printed its link; check 5's second command 200 where the inner proxy was open and 000 where nothing listened. Step 2 of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away): the list with and without a deleted organization; then 1,131 spellings of `/signup`, `/login` and a deleted organization's status page against v0.2.0, passing on named addresses only, compared as sent, half decoded and decoded: none got through. Refusing the three by name let 33 through compared as sent and 6 half decoded. A proxy that tidies the address after judging it let 18 through, and the check printed 405 for it. During the switch to v0.2.0 `/signup` and the deleted organization, asked 240 times, answered 403 each time. A proxy moved from `pulse_default`'s place to `pulse_edge`'s and restarted reached the api and no longer Postgres | not timed |
