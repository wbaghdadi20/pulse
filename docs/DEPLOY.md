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
starts that stack on every pull request, with the shipped TLS proxy, the memory
limits and the networks below. Where to run it (a VM, a cluster, a managed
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
| `proxy`, optional | `caddy`, by digest | `PULSE_PROXY_MEMORY`, 384m | `pulse_edge` only; ports 80 and 443 on IPv4 (`PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT`; keep them) |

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
  beside them; disk for the database and seven days of dumps.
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
- IPv4 for clients: an A record for the host name and no AAAA record. The shipped
  proxy listens on IPv4 only (_The shipped proxy_, below, says why).
- Rootful Docker with its iptables rules on (the default). Rootless Docker with
  its default port driver, or a daemon with `"iptables": false`, hands every
  connection to a published port through a userland proxy, so the proxy sees one
  address for every client, over IPv4 too, and every client shares one login
  limit. Neither is supported.
- TLS in front of Pulse, always: Pulse never ends TLS itself, and clients must
  never reach it over plain HTTP from outside the host. Either the shipped proxy (Caddy, the `proxy` profile:
  a name in public DNS pointing at the host and ports 80 and 443 open, or
  `PULSE_PROXY_TLS=internal` on a staging host), or a proxy or load balancer of
  your own (_TLS in front of Pulse_, below, says what it must do).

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
   - HTTPS: with the shipped proxy, uncomment `COMPOSE_PROFILES=proxy` and set
     `PULSE_DOMAIN` to the host name and `PULSE_PROXY_TLS` to `acme` (or
     `internal` without public DNS); with your own, leave the three as they are;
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
9. With the shipped proxy: _The proxy check_, below. With your own: the checks of
   _TLS in front of Pulse_, below.
10. After an hour without surprises: `PULSE_HSTS_SECONDS=31536000` in `.env`, then
   `make up`. Undo: set it back and `make up` (a browser that saw the longer value
   keeps to HTTPS until it runs out).
11. The first account and its organization: `POST /signup` at your host name over
    HTTPS, as in README, _Quick start_, step 8.

Never prune the images of the release that runs, nor those of the one before it,
until the next upgrade has succeeded: a rollback reuses them when the registry
cannot be reached.

## TLS in front of Pulse

Pulse never ends TLS itself. On a production host the API must sit behind TLS:
a proxy in front of it ends it,
and `PULSE_HTTPS=true` tells Pulse to trust it
([ADR 0042](adr/0042-production-defaults-on-one-compose-host.md)). Which proxy
is the host's choice: the shipped one (_The shipped proxy_, below), or your own,
which must do what this list says.

What the proxy must do:

- end TLS for Pulse's host name, and answer plain HTTP on port 80 with a redirect to HTTPS;
- pass the `Host` header as the client sent it;
- set `X-Forwarded-Proto` to `https`, replacing any the client sent;
- add the client's address to `X-Forwarded-For`;
- **wait for slow clients itself.** The api answers `WEB_CONCURRENCY` requests at a time, so a
  request reaches it only once its whole body has arrived, and an answer is taken from it at
  once, however slowly its client reads. nginx does both unless `proxy_request_buffering` or
  `proxy_buffering` is `off`; Caddy does neither until told to (`deploy/Caddyfile`);
- refuse a body over 64 KiB (the API's largest documented one is 29 KB), and give up on a client
  that takes more than 30 seconds to send a body, or 2 minutes to read an answer;
- limit the connections of one client address and, over HTTP/2, the requests of one connection
  (nginx: `limit_conn`, `http2_max_concurrent_streams`);
- reach the api at `127.0.0.1:8100` from the host, or at `api:8000` from a container on
  `pulse_edge`, the network the release overlay gives the api for its proxy. The api is
  published on the host's loopback only.

Only the proxy may reach the api. With `PULSE_HTTPS=true` Pulse believes the
`X-Forwarded-Proto` it receives, and with `PULSE_NUM_PROXIES` above 0 the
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

The first time, on the production host, in the repository's root folder:

1. In `.env`: `PULSE_HTTPS=true`, `PULSE_HSTS_SECONDS=3600` (an hour, while you
   check), `PULSE_NUM_PROXIES=1` (`2` with a load balancer or CDN in front of
   your own proxy; never in front of the shipped one), and the host name in `DJANGO_ALLOWED_HOSTS`, next to `localhost`
   (`DJANGO_ALLOWED_HOSTS=pulse.example.com,localhost`).
   **Undo: `PULSE_HTTPS=false` in `.env`, then `make up`.**
2. `make deploy-check`: prints `System check identified no issues (2 silenced).`
3. `make up`. **Undo: as in step 1.**
4. The checks below. Then `PULSE_HSTS_SECONDS=31536000` in `.env`, and `make up`.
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

Then the same through the proxy, from any machine:

```bash
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://pulse.example.com/t/acme/status
curl -sI https://pulse.example.com/health | grep -i strict-transport-security
curl -s -H "Authorization: Bearer $TOKEN" 'https://pulse.example.com/t/acme/monitors/?limit=1' | python3 -c 'import json, sys; print(json.load(sys.stdin)["next"])'
```

The first prints `301 https://pulse.example.com/t/acme/status` (from Pulse or your
proxy; the shipped one answers `308`). The second prints the HSTS line. The third, with an access token
(`TOKEN`, from `/login`) of a member of an organization with two monitors or more,
prints a `next` link that starts with `https://`. An `http://` link there means the
proxy does not send `X-Forwarded-Proto`.

### The shipped proxy

`compose.yaml` has an optional `proxy` service: Caddy, pinned by digest, with
`deploy/Caddyfile`. It is off until `.env` sets `COMPOSE_PROFILES=proxy`; a host
behind a proxy or load balancer of its own leaves it off, and sets
`PULSE_NUM_PROXIES` to the number of proxies in front of Pulse. With it on:

- it answers ports 80 and 443 (`PULSE_PROXY_HTTP_PORT`, `PULSE_PROXY_HTTPS_PORT`)
  on every IPv4 address of the host, redirects HTTP to HTTPS (`308`), and forwards
  to `api:8000` over a network of its own, `pulse_edge`, which only `api` joins: it
  cannot reach Redis or Postgres. HTTP/1.1 only, for the reason below;
- IPv4 only: Docker hands an IPv6 connection to a published port through its
  userland proxy, and Caddy would see Docker's gateway instead of the client, so
  every IPv6 client would share one address and one rate limit. Give `PULSE_DOMAIN`
  an A record and no AAAA record. That a client on another machine reaches Caddy
  with its own IPv4 address is Docker's documented NAT behaviour, not tried here:
  _The proxy check_, step 4, below, checks it on the host;
- it gets and renews the certificate for `PULSE_DOMAIN` itself: from Let's Encrypt
  with `PULSE_PROXY_TLS=acme` (the name must resolve to the host and port 80 be
  reachable), or from its own authority with `internal`, for a staging host without
  public DNS. Which authority to use is the operator's choice; another one, or a
  certificate of your own, means a proxy of your own. Certificates and the ACME
  account stay in the volume `caddydata`;
- it replaces any `X-Forwarded-For` and `X-Forwarded-Proto` the client sent with its
  own (no `trusted_proxies` in the Caddyfile), so `PULSE_NUM_PROXIES=1` is right.
  For the same reason it does not go behind a load balancer or CDN: every client
  would look like the load balancer, and share one rate limit;
- slow clients wait in it, not in the api: it answers `413` to a body over 64 KiB, gives up
  after 30 seconds on a body, 15 on a client that stops reading (or takes less than about 20 KB a
  second of an answer over 650 KB) and 2 minutes on an answer. With 20 requests in progress,
  `/docs`, `/schema` and `/static/` wait up to 5 seconds, then answer 503;
- it speaks HTTP/1.1 only, so that each request takes a connection, and it does not limit
  connections itself. **Limit them in the firewall in front of it: 75 for each client address**
  (_Limiting connections_, below);
- it stops at start, naming the setting, while `PULSE_DOMAIN` or `PULSE_PROXY_TLS`
  is missing.

Turning it on, its checks and what to do when the certificate fails:
_The proxy check_, below. CI's `compose` job runs it with
`internal` on every pull request: redirect, HSTS, a forged `X-Forwarded-For` not
believed, slow clients. Why Caddy, and the other options: [ADR 0053](adr/0053-deployment-artefact.md).

#### Limiting connections

75 connections leave a quarter of the proxy's 384 MB free whatever they carry. That is a limit, not
a reservation: the proxy ordinarily uses about 53 MB. Without a limit on connections, hundreds of
full requests at once stop it until Docker starts it again
([ADR 0053, _Slow clients_](adr/0053-deployment-artefact.md#amended-2026-12-26-slow-clients)).

Docker's published ports do not pass the chain `INPUT`, where `ufw` and most rules are: a limit there
does nothing. Docker keeps the chain `DOCKER-USER` for the host's own rules. The rules need the name of
the interface that clients arrive on. On the host, this prints the one of its default route:

```bash
ip -4 route show default | sed 's/.* dev \([^ ]*\).*/\1/'
```

Then, also on the host, with that name in place of `eth0`, and once for each interface if clients arrive
on several:

```bash
sudo iptables -I DOCKER-USER -i eth0 -p tcp --syn -m conntrack --ctorigdstport 443 -m connlimit --connlimit-above 75 --connlimit-mask 32 -j REJECT --reject-with tcp-reset
sudo iptables -I DOCKER-USER -i eth0 -p tcp --syn -m conntrack --ctorigdstport 80 -m connlimit --connlimit-above 75 --connlimit-mask 32 -j REJECT --reject-with tcp-reset
```

- **`-i eth0` counts only what comes in from outside.** Never leave it out: Pulse's own checks pass the
  same chain on their way out to ports 443 and 80, and after 75 without an answer the rule would refuse the
  checks of healthy sites, as false incidents for every organization;
- `--ctorigdstport` is the port published on the host (`PULSE_PROXY_HTTPS_PORT`, `PULSE_PROXY_HTTP_PORT`).
  Port 80 only redirects, but thousands of connections there fill the same memory. Each rule counts its own port;
- `--connlimit-above 75` refuses an address's 76th connection, `--connlimit-mask 32` counts each
  IPv4 address by itself. The proxy publishes its ports on IPv4 only, so `ip6tables` needs no rule.

To undo them, with the same name:

```bash
sudo iptables -D DOCKER-USER -i eth0 -p tcp --syn -m conntrack --ctorigdstport 443 -m connlimit --connlimit-above 75 --connlimit-mask 32 -j REJECT --reject-with tcp-reset
sudo iptables -D DOCKER-USER -i eth0 -p tcp --syn -m conntrack --ctorigdstport 80 -m connlimit --connlimit-above 75 --connlimit-mask 32 -j REJECT --reject-with tcp-reset
```

The rules survive a container's restart, not the host's: keep them with whatever sets the host's
firewall. Tried on Docker 29.10 inside a container, not on a production host: of 120 connections from
each of two addresses, 75 each were let in, and 75 of 120 on each port; the same limit in `INPUT`
let in all. With 100 unanswered connections going out from a container, a healthy server still
answered it; without `-i` it was refused.

Connections that carry nothing count too, for the 5 minutes Caddy keeps them. A browser opens up to 6,
so a dozen people behind one office address can reach 75. For more, raise both together: 3.5 MB of
`PULSE_PROXY_MEMORY` for each connection, and a third on top.

## The proxy check

On a host that runs the shipped proxy (`COMPOSE_PROFILES=proxy`), with your host
name in place of `pulse.example.com`, from any machine:

1. `curl --silent --output /dev/null --write-out '%{http_code} %{redirect_url}\n' http://pulse.example.com/health`
   prints `308 https://pulse.example.com/health`: plain HTTP goes to HTTPS.
   Changes nothing.
2. `curl --silent --show-error --head https://pulse.example.com/health` prints
   `HTTP/1.1 200 OK` and a `strict-transport-security` line, with no certificate
   error. A certificate error, or `curl: (35)`: step 3. Changes nothing.
3. `make logs SERVICE=proxy`: Caddy's log, followed (Ctrl+C stops). An ACME
   error names its cause: the name does not resolve to this host, or port 80 or
   443 is closed. Fix DNS or the firewall; Caddy retries by itself. Changes
   nothing.
4. Pulse sees each client's own address. From one machine:
   `for i in 1 2 3 4 5 6; do curl --silent --output /dev/null --write-out '%{http_code} ' -H 'Content-Type: application/json' -d "{\"email\":\"check$i@example.com\",\"password\":\"not-the-password\"}" https://pulse.example.com/login; done; echo`
   prints `401 401 401 401 401 429`: six failed logins, the sixth over the limit of
   5 a minute for one address. Then, within the same minute, the same command from
   a second machine with another public address prints `401` first. A `429` there
   means both machines reach Pulse as one address (an IPv6 path, rootless Docker,
   a daemon with `"iptables": false`, or a load balancer in front): every client
   then shares one limit. No account is touched
   (the emails exist nowhere); the first machine waits a minute to log in again.

With `PULSE_PROXY_TLS=internal`, curl does not trust Caddy's own authority: add
`--insecure` to step 2 on a staging host, or trust its root, which
`deploy/release compose cp proxy:/data/caddy/pki/authorities/local/root.crt caddy-root.crt`
copies out of the container (then `--cacert caddy-root.crt`).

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
| 2026-12-14 | The developer's machine, Compose 5.6.1, a Compose project of its own, images built from the branch under the overlay's names, ports moved | _The proxy check_ steps 1 to 3 with `PULSE_PROXY_TLS=internal`, and step 4's first machine (the second machine not tried); `deploy-check`'s mode refusal; memory limits, worker concurrency and networks; the proxy reaching only `api`; the stack migrated and started from the overlay, healthy; the `sed` and `echo` edits of `.env` on a copy (mode kept); `git clone --branch` on a tag | not timed |
| 2026-12-15 | GitHub Actions, the release workflow started by hand on `main` at 5e8a79f (run 49432583367) | A rehearsal (README, _Releases_): `version`, `build` and every `ci` job green on the two candidate images, `promote` and the weekly scan skipped; tags, release pages and `pulse:latest` unchanged; both packages readable without a login; five of the six candidate versions deleted, GitHub refusing the last `pulse-backup` one | not timed |
| 2026-12-18 | The developer's machine, Docker 29.9.2 (containerd image store), Compose 5.6.1, a Compose project of its own with its api and Postgres ports moved; `registry:2` on `localhost:5055` holding `pulse` and `pulse-backup` built from the branch as v0.3.0 and the real v0.2.0 copied in by digest (`imagetools create --tag`); `release-images.txt` written by `.github/release_notes.py` and served through a `curl` shim; `PULSE_REGISTRY=localhost:5055` | Refused before any Compose call, nothing created or recorded: no asset, a wrong digest in it, the registry's tag moved to another image; a bare `docker compose -f compose.yaml -f compose.release.yaml` refused at interpolation. Then _Running one_ steps 3 to 8 (`verify-release`, `deploy-check`, `preflight`, `up`, `deployed` naming the verified digests, `releases`); `make up` again with the asset unreachable (no request: recorded); the images removed, then pulled again by digest; the hand commands of DEBUGGING.md and RESTORE.md, the latter's `config \| jq` check on a host with no record (the `verified` lines on stderr, `jq` reading Compose's output alone); _Rolling back_ steps 1 to 4 to v0.2.0 (its committed digest, `pulse-backup` v0.3.0's; schemas `0.2.0, ready, newest 0.3.0`), which needed `PULSE_WEBHOOK_URL` and `PULSE_WEBHOOK_SECRET` in `.env`, as _Running one_, step 2 says to keep, and its undo | `verify-release` 5 s, `deploy-check` 2 s, `preflight` 7 s, `up` 17 s, the rollback's `up` 13 s |
| 2026-12-28 | The developer's machine, Docker 29.9.2, a Compose project of its own, the real v0.2.0 and images built from the branch; `docker compose` typed in place of `make` and `deploy/release` | How long an upgrade from v0.2.0 and a rollback to it stop things. Checks: 10 monitors every 10 s, 2 every 30 s, the longest time between two checks of a 10 s one. API: `/health` asked every 0.1 s, the longest time between two answers. The steps of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away) with the shipped proxy, and `make backup` during a dump, which it waited for | Checks: 17 to 20 s with no slow check (2 upgrades, 3 rollbacks), 34 to 36 s with two of 20 s under way (2 and 2). API: 3.8 to 6.4 s with no slow request (2 upgrades, 1 rollback), 26.7 to 27.8 s with a "check now" of 25 s under way (1 upgrade, 2 rollbacks) |
| 2026-12-28 | The same machine, a Compose project of its own with its ports moved, the real v0.2.0 and images built from the branch as v0.3.0 in a `registry:2`; `deploy/release compose` as printed, its record of verified digests written by hand | The steps of [from-v0.2.0.md](upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away) typed in one go, 1 to 4, then _Rolling back_ steps 1, 3 and 4 (the commands behind `make`), their undo and step 5: an active and a deleted organization, each with a monitor on Azure's address and one whose host does not resolve. All four were listed and deleted, the second organization restored by its owner for it; v0.2.0 checked none of them; sign-up, logins and the deleted organization answered 403, 403 and an empty 404, and as before after step 5; a deleted monitor was restored | not timed |
