# 53. Deployment artefact: images built once and promoted, and what Pulse ships and tests

- Status: accepted and built, 2026-12-14: D2 to D4 with the release promotion, D1 and D5 to D9 with the
  production overlay and `docs/DEPLOY.md`. D10 is a step at handover, not built here. Amended 2026-12-18:
  `release.yml` publishes the release page and its digests; a release host runs only the images whose digests the
  release published, which replaces D4; the weekly scan moves to `image-scan.yml` and reports through issues; each
  image's name comes from its release's record, so no file names the repository's account. Amended 2026-12-25: a
  version's tag never moves. Amended 2026-12-26: Postgres gets 256 MB of shared memory, and slow clients wait in the
  proxy (all below).
- Date: 2026-12-14
- Amends: [ADR 0020](0020-ci-and-releases.md) (releases are promoted, not rebuilt),
  [ADR 0029](0029-backups.md) (where a release host's `backup` comes from),
  [ADR 0042](0042-production-defaults-on-one-compose-host.md) (§4's proxy and production overlay),
  [ADR 0043](0043-supply-chain-checks.md) (the backup image is published and attested; what production runs is
  scanned weekly).
- Builds on: [ADR 0041](0041-releases-that-stay-compatible.md) (migrate first, the release drill),
  [ADR 0042](0042-production-defaults-on-one-compose-host.md) (the production defaults on one Compose host).

## Context

acksession must install, upgrade and roll back Pulse by following a document, running exactly the images CI
tested, without a developer. Before this decision:

- `release.yml` ran `ci.yml`, which built and tested `pulse:ci`, then its `publish` job built the image again and
  pushed that second build. ADR 0020 and ADR 0043 both named promotion as the next move.
- The backup image was never published. `compose.release.yaml` swapped only api, worker and beat to the registry,
  so a production host built `backup/` itself, running `apt-get upgrade` at deploy time: the container that holds
  every dump and the database login ran bytes CI never scanned.
- Nothing recorded which digest a tag named, so a tag overwritten in the registry would go unnoticed.

- No production-only configuration existed: no memory limits, no TLS proxy, and api and worker stayed on
  `pulse-targets` (ADR 0042 §4 left both for later). Nothing scanned the postgres and redis images production runs,
  nor a released image once it aged (ADR 0043).

Where Pulse runs is acksession's decision, not Pulse's (the owner, 2026-12-14): Pulse ships images and Compose
files, says what it tests, and chooses no platform, vendor or provider for them.

## Decisions

### D1. What Pulse ships and tests: Compose on one Linux host with the release images

Pulse does not choose where it runs (the owner, 2026-12-14). It ships the two images and the Compose files, and
tests one configuration: Docker Compose on one Linux host running the release images, which CI's `compose` job
starts on every pull request with the overlay and the proxy. `docs/DEPLOY.md` is written for it. On another
platform, what carries over and what changes, with no recommendation between them:

| Platform | Carries over | Changes |
| --- | --- | --- |
| One Linux host, Compose (tested) | everything | nothing |
| A managed container service | the images, `release.yml`, the digests, the weekly scan | api, worker, beat and backup as the service's tasks; `migrate_all` as a one-off task before each upgrade; beat as exactly one task; the dumps on the service's storage; secrets from its store; its own TLS and limits |
| Kubernetes | the same | `/health` as liveness and `/ready` as readiness; `migrate_all` as a pre-upgrade job; one beat replica; a volume or object store for the dumps; Secrets; an ingress in place of the proxy; requests and limits in place of the overlay's |
| Managed Postgres or Redis, on any of them | everything else | `POSTGRES_*`, `PULSE_REDIS_URL`, `CELERY_BROKER_URL` point at them; `backup` needs `pg_dump` access; the overlay leaves out the two services |

### D2. Build once, test the digest, promote

| Option | Gives | Costs |
| --- | --- | --- |
| Rebuild at the tag (before) | nothing to change | the shipped bytes are not the tested bytes |
| Push every `main` commit; the tag re-labels it | promotion | `packages: write` on every push; a registry full of unreleased images; a PR's build still differs from main's |
| **At the tag: build and push by digest, run `ci.yml` on those digests, then tag the same digests** (chosen) | byte-identical; nothing pushed except at a release; one set of image tests | `ci.yml` learns to take an image; one untagged image per failed release |

`release.yml` runs `version` (the tag is the API version; first, so a wrong tag pushes nothing), `build`
(both images, pushed with `push-by-digest`, no tag, with an SBOM and max-mode provenance), `ci` (`ci.yml` with the
inputs `image` and `backup_image`, full `name@sha256:` references), and `promote`
(`docker buildx imagetools create` per image, the tags from the same `metadata-action` semver rule as before, so a
pre-release never moves `latest`; each tag read back and compared with the tested digest; the digests written to
the run's summary; since 2026-12-25 it judges every tag first, last amendment below). Only `build` and `promote` hold `packages: write`; `ci`, which runs the tests and third-party
scanners, reads only. `concurrency: release` with no cancelling: two tags promote one after the other. The called
`ci.yml` takes its group from the caller's `github.ref`, so a release's run gets the suffix `-candidates`: a rehearsal
dispatched on `main` would otherwise wait in `main`'s CI group, where a newer waiting run cancels the older one.

In `ci.yml`, each job that built an image (`ci`, `backup`, `compat`, `compose`) pulls the input instead when it is
set, by digest only (a tag fails the step), and tags it under the local name it used before. Every later step,
the Grype gates included, is unchanged and runs on the candidate. Without inputs the jobs build as before.

`release.yml` also runs on `workflow_dispatch`: a rehearsal that builds, pushes untagged candidates and tests
them. The tag check is skipped (a step condition, so `build` still runs) and `promote` runs only on a pushed tag.
`build` runs on a dispatch from `main` only (the owner's decision, 2026-12-14), so a rehearsal never pushes a branch's
unreviewed images. A pushed tag builds the commit it names, so `version` also refuses a tag whose commit is not on
`main` (`git merge-base --is-ancestor` against `main` fetched in that run), before anything is pushed.

What that check holds, exactly: GitHub runs a tag's workflow from the tagged commit's own `release.yml`. So it catches
a mistaken tag on a commit that carries the check, which is every commit from this release on. It does not stop a tag
on an older commit whose `release.yml` predates it, a branch that edits the step out, or anyone with write access, who
can also publish through any workflow given `packages: write`. "On `main`" also means "reachable from `main`": a
commit merged and later reverted passes. What keeps unreviewed code out of the packages is the release procedure
(tag a commit of `main`, README "Cutting one") and who may push tags (the repository's writers; since 2026-12-25 its admins only, by a
ruleset an admin can edit or delete); the check catches mistakes within that.

| Option | Gives | Costs |
| --- | --- | --- |
| Rely on the release procedure (tag a commit of `main`) and on who may push tags | nothing to build | a tag on a branch's commit publishes code no one reviewed on `main` |
| A tag ruleset on GitHub | enforced by GitHub | GitHub's tag rules say who may create a tag, not which commit it names |
| **`version` refuses a commit `main` does not contain** (chosen, 2026-12-14), with the procedure and write access above it | a mistaken tag on a branch's commit stops before anything is built | only for commits that carry the check; not a barrier against a writer; a tag on an old or reverted commit of `main` passes; a full clone in `version` |

GitHub keeps one waiting run per concurrency group, so a third run cancels the waiting one; nothing
of it is tagged and it is re-run by hand.

### D3. `pulse-backup` published beside `pulse`

`ghcr.io/<owner>/pulse-backup`, same tags, SBOM and provenance. `compose.release.yaml` runs `backup` from it with
`build: !reset null`. Its tag is `${PULSE_BACKUP_VERSION:-${PULSE_VERSION}}`. The backup image must be the one of the
release that migrated the database: `backup.py` writes to tables that release's migrations made (a restore of one
organization records itself in `public.operator_events`, which v0.2.0 lacks). `PULSE_BACKUP_VERSION` is set only after
a rollback to v0.2.0, which published none, and names the release being left, whose migrations stay. A first install
of v0.2.0 is done from the v0.2.0 checkout, whose overlay builds `backup`.

| Option | Gives | Costs |
| --- | --- | --- |
| Keep building `backup/` on the host (before; ADR 0029's choice) | no second image | unscanned bytes holding every dump; the checkout must match the release |
| **Publish it with the release** (chosen; ADR 0029's other option) | one version for everything on the host; scanned and attested bytes | a second package; `PULSE_BACKUP_VERSION` for rolling back to v0.2.0 |
| Publish v0.2.0's backup image after the fact | no `PULSE_BACKUP_VERSION` | a build from today's Debian, never tested at that tag |

### D4. Digests recorded and compared at deploy, not pinned in `.env`

Replaced on 2026-12-18: _Amended 2026-12-18: a release host runs only the images whose digests the release
published_, below.

| Option | Gives | Costs |
| --- | --- | --- |
| Deploy by tag only (before) | simple | a tag can be overwritten by anyone with package write, and nothing notices |
| `.env` pins `@sha256:` | the registry cannot swap the image | the digest exists only after the tag; two more values per upgrade; CI's PR runs have no registry digest |
| **Tag in `.env`; digests in the release notes; the host compares** (chosen) | a swap is caught at the step that matters, through another trust path (the Actions run and the notes, not the registry) | a comparison by hand |

The release notes get an _Images_ section copied from `promote`'s summary. `make deployed` prints, read-only, the
image and registry digest of api, worker, beat and backup (`docker inspect` of each container's image);
_Running one_ compares them with the notes.

### D5. `compose.release.yaml` is the production overlay

No new file: development never loads it, so its stack is unchanged. It adds:

- memory limits (`deploy.resources.limits.memory`, honoured outside Swarm) on api, worker, beat, redis, backup and
  proxy, each a `PULSE_*_MEMORY` variable with a default. Not on postgres: the limits exist so a runaway process is
  killed and restarted before the host's out-of-memory killer picks Postgres, which sizes itself. No CPU limits: a
  throttled check would record false latency;
- the worker's concurrency, `PULSE_WORKER_CONCURRENCY`, default 4. Celery's default is the host's CPU count, which
  a memory limit would not follow;
- `networks: !override [default]` on api and worker. Production's private-host allow-list is empty, so
  `pulse-targets` gave them nothing to check and opened `api:8000` to every container on it (ADR 0042 §4).

The defaults were measured on 2026-12-14 on the developer's machine (16 cores), the overlay's stack in a Compose
project of its own: the load test's data (`loadtest/seed.py`), Locust at 50 users (5 a second) for 2 minutes on the
api, the worker at concurrency 4 running the seeded monitors, a dump and the hourly roll-up during it, `docker stats`
every 2 s (120 samples). The same stack was sampled again after about 30 minutes of running the seeded monitors,
with the proxy on and its HTTPS checks done (24 samples). Peaks and defaults (about twice the higher peak, rounded
up; more for the smallest, whose work grows with the data):

| Service | Under load | After 30 minutes | Default |
| --- | --- | --- | --- |
| api (2 gunicorn workers) | 242 MiB | 166 MiB | 512m |
| worker (concurrency 4) | 345 MiB | 463 MiB | 960m |
| beat | 93 MiB | 102 MiB | 192m |
| redis | 20 MiB | 18 MiB | 128m |
| backup (a 35 MB dump) | 34 MiB | 21 MiB | 128m |
| proxy (Caddy) | not running | 53 MiB | 384m (128m until 2026-12-26: _Slow clients_, below) |

The api needs more when both processes check a password at once: 447 MiB (measured 2026-12-26,
[ADR 0010](0010-check-deadline.md)), which leaves 65 MiB of its 512.

The worker grew between the two samples; whether it levels off was not measured over hours, so its default is the
one most likely to need raising (DEBUGGING.md, _A container was killed for its memory_). Together 2,304 MiB, 56% of a
4 GB host, leaving the rest to Postgres (1.2 GiB at its peak in the same run) and the
system. Redis has no `maxmemory`: the queue must never evict, so past its limit it is killed and restarts from its
append-only file, losing at most about a second (ADR 0042). A worker killed at its limit loses its running check
and can leave an alert `pending` (README, _When the worker is killed anyway_).

> Since 2026-12-15 no alert stays behind that way: a delivery left `pending`, or `sending` by a killed
> `deliveries`, is queued again within minutes ([ADR 0062](0062-unsent-deliveries.md)).

### D6. A TLS proxy shipped, off by default, its certificate authority the operator's choice

| Option | Gives | Costs |
| --- | --- | --- |
| Requirements in the README only (before) | nothing to run | each operator writes and tests a proxy config; HTTPS was the one part CI never saw |
| nginx and certbot | ubiquitous | a renewal job and reloads; two services and more config |
| Traefik with Docker labels | discovery | needs the Docker socket, which is root on the host (rejected for autoheal, ADR 0042 §2) |
| **Caddy, pinned by digest, `deploy/Caddyfile`, in profile `proxy`** (chosen) | certificates obtained and renewed by itself, HTTP redirected, a client's `X-Forwarded-*` replaced; a few lines of config; CI tests it with Caddy's own authority | one more image to pin and scan |

It is off unless `.env` sets `COMPOSE_PROFILES=proxy`: which proxy fronts Pulse is the operator's choice, and a host
behind a load balancer of its own leaves it off (Caddy replaces every incoming `X-Forwarded-For`, so behind a load
balancer every client would look like it). The contract had the production template turn it on; the owner's rule
of 2026-12-14 (ship a safe default, usually off, and choose no provider) turned that round. For the same reason
`PULSE_PROXY_TLS` has no default: `acme` asks Let's Encrypt, a provider, and `internal` gives a certificate no
browser trusts. The proxy stops at start, naming the setting, until both `PULSE_DOMAIN` and `PULSE_PROXY_TLS` are set.
HTTP/3 is off because only TCP 443 is published. Caddy gets no Docker socket and no volume but `caddydata` and the
Caddyfile (read-only), joins only `pulse_edge`, a network of its own that the release overlay adds to `api` and
nothing else (so Redis and Postgres are out of its reach), publishes 80 and 443 on IPv4 only (Docker would hand
IPv6 connections to it through its userland proxy, which hides the client's address), and keeps its admin endpoint on its own loopback, where its
health check reads it.

### D7. `.env` readable by the deploy account only

On one host the secret store is the deploy account's `.env`, mode 600, with a copy of its secrets in acksession's
password manager. `make deploy-check` refuses any other mode, naming `chmod 600 .env`, before running Docker.
A `*_FILE` variant of each secret is not built: on one host the files would sit on the same disk as `.env`, and
reading a container's environment already takes root. Signal: a platform that mounts secrets as files.

### D8. A weekly scan of what production runs

(Amended 2026-12-18: its own workflow, and issues; below.)

Jobs `released-images-list` and `released-images` in `ci.yml`, on `schedule` and `workflow_dispatch` only, so they
block no pull request, merge or release. They run Grype as the other gates do (`.grype.yaml`, fixed only, High and
above) on the newest release that is not withdrawn (`.github/compat_baseline.py`), both its images, and on every
image of `compose.yaml` that is not built and not in the demo profile (postgres, redis, caddy; a new one is picked
up). A release that published no `pulse-backup` says so in the run's summary and is skipped. Red means a PATCH
release or a digest pull request (DEBUGGING.md). Rejected: gating pull requests on the upstream postgres image
(35 fixable Highs on 2026-12-10 that Pulse cannot fix; ADR 0043 rejected that many dated exceptions), and building
Pulse's own Postgres image.

### D9. `docs/DEPLOY.md` is the operator's one procedure

README's _Running one_, _A planned stop_, _Rolling back_ and _First install, or upgrading from v0.1.0_ moved there
as they were. The README keeps each heading with a pointer, so the links in old release notes, ADRs and Pulse's own
messages still land. New there: what is tested, the host, the first deployment, the proxy check, the steps for
handover and a "Tried on" table.

### D10. The timed drill on staging: at handover

A fresh host, a new user, `docs/DEPLOY.md` only: first deployment of a release, upgrade to the next with a
migration, rollback, each step timed. It needs acksession's staging host and two releases that carry the
artefact, so it is not a criterion of this work (the owner, 2026-12-14): `docs/DEPLOY.md` lists it under
_To do at handover_, and it is a known limit until it is done.

## Consequences

- What a host runs is the image CI tested, byte for byte, for both images.
- A failed release leaves untagged candidates in the registry; they are deleted by hand, never one a tag needs
  ([DEPLOY.md, _The two images_](../DEPLOY.md#the-two-images)).
- `build` and `ci` have run once on GitHub, in a rehearsal on `main` (2026-12-15, run 49432583367, all green, nothing
  tagged). `promote` and the tag checks of `version` run for the first time at the next tag.
- A rehearsal's candidates are deleted by hand; GitHub refuses to delete a package's last version, so one untagged
  `pulse-backup` version from the rehearsal stays until a release adds others.
- A host on a checkout from before this pulls `pulse-backup` at its first upgrade; the `backups` volume is kept.
- Rolling back to v0.2.0 needs `PULSE_BACKUP_VERSION` set to the release being left.
- A release host runs with memory limits and api and worker off `pulse-targets`; development is unchanged.
- HTTPS through the shipped proxy is tested in CI on every pull request.

## Known limits

- A host trusts GitHub's TLS, immutable releases and its checkout's `origin` for the digests it runs (amendment
  below); attestations stay unsigned (ADR 0043).
- Released images age: a base-image fix reaches production only with a PATCH release.
- Untagged candidates from failed releases stay until deleted by hand.
- Nobody has yet deployed Pulse from `docs/DEPLOY.md` alone on a fresh host (D10, at handover).
- The tag check runs from the tagged commit's own workflow: it catches mistakes, not a writer (D2).
- The shipped proxy serves IPv4 clients only, and that a remote client keeps its address was not tried on a real
  host (D6); `docs/DEPLOY.md`, _The proxy check_, step 4 checks it.
- Postgres has no memory limit. A container killed at its limit restarts; a worker loses its running check and can
  leave an alert `pending`; Redis loses about a second of queue.

  > Since 2026-12-15 no alert stays behind that way ([ADR 0062](0062-unsent-deliveries.md)).
- Upstream postgres, redis and caddy can carry fixable Highs Pulse cannot fix; the weekly scan comments on its
  `image-scan` issue every week until upstream ships a fix, seen by whoever watches the repository's issues.
- The memory defaults come from one machine and one load, and the worker's grew during the measurement; another
  load needs its own measurement.
- amd64 only.
- The tested configuration is one host: no HA, a single point of failure.

## When to revisit

- **acksession picks a platform**: D1's table says what changes; the images and `release.yml` stay.
- **An OOM kill in production** (`docker inspect --format '{{.State.OOMKilled}}'`): measure that service under the
  real load and raise its default.
- **A load balancer of acksession's in front of Pulse**: the shipped proxy stays off, or gets `trusted_proxies`.
- **IPv6 clients**: `enable_ipv6` on `pulse_edge` and an IPv6 publish, tried with step 4 of the proxy check.
- **A second admin of the repository**: since 2026-12-25 a ruleset lets only admins create `v*` tags, and another lets
  nobody move or delete one.
- **An arm64 host**: a multi-platform build in `build`, and `ci` on each platform.
- **The registry moves**: nothing to change in the repository (the last amendment below); a mirror is
  `PULSE_REGISTRY` on the hosts.
- **acksession requires signing or an admission policy**: sign the digests in `promote`.
- **Untagged candidates exceed about 20**: prune them in a scheduled job.
- **More than one host**.

## Amended 2026-12-18: `release.yml` publishes the release page and its digests

Before, the release page was made by hand after `promote`: the notes template filled in on a person's machine, the
_Images_ table copied from the run's summary, then `gh release create`. The notes were written after the merge and
reviewed by nobody, and a digest could be mistyped. Immutable releases are on for the repository (the owner,
2026-12-16): once published, a release's tag and assets are locked; its title and text are not.

| Option | Gives | Costs |
| --- | --- | --- |
| The page by hand (before) | no code | notes written after the release and read by nobody first; digests copied by hand; a step after the release that can be forgotten |
| Upgrade actions only as `BREAKING CHANGE:` footers, printed by a changelog tool | nothing to write apart from the commit | breaking changes only, never a configuration or deployment step; commit text cannot be corrected after merge |
| **Upgrade notes in the repository, `docs/upgrade/from-v<the last release>.md`, written by the pull requests that create the need and checked by CI; a `notes` job after `promote` composes and publishes the page** (chosen) | every published word was reviewed on `main` before the release; the digests come from the run, never typed; the page exists only once the images are tagged | one file per release, and a check that it exists and is complete |

`notes` needs `version`, `build` and `promote`, runs only on a tag ref, and is the one job with `contents: write`
(`packages` stays with `build` and `promote`); its checkout keeps no token. `.github/release_notes.py` checks the
upgrade file (`tests/test_release_notes.py` runs the same check in CI once the version differs from
`PREVIOUS_RELEASE`), composes the page (_Before upgrading_, _Images_, _Highlights_, _What is new_ from the draft's
changelog or GitHub's generated notes, _Deprecated_; relative links pointed at the files at the tag of
`GITHUB_REPOSITORY`), and attaches the digests as `release-images.txt` (`version <tag>`, then one line per image:
`pulse|pulse-backup <name> sha256:<64 hex>`). The asset goes on while the release is a draft, so it is locked once
published: a draft found for the tag (a release tool's) gets the asset, then is published; with no release, `gh
release create` with the asset makes a draft, uploads it, then publishes it (read in gh 2.103's source). A release
already published is never changed: `notes` succeeds when its asset holds these digests, and fails when the asset
is missing or names others. D4 was left as it was, the host comparing by hand with `make deployed`; the asset is
what a check on the host can read instead of the page's text, which stays editable (the next amendment).

Trade-offs: an upgrade file must exist before every release, even one that needs nothing ("**Nothing beyond the
usual steps**" and "None."); a release whose `notes` cannot attach the asset is never published; a release
published without the asset (by hand, or before this) can never get it, and is withdrawn instead.

When to revisit: the release page is written by another tool (release-please's draft is already taken as the
changelog); acksession requires signed release metadata (then the asset is signed or attested in `notes`); or
immutable releases are turned off, which makes the asset as editable as the text.

## Amended 2026-12-18: a release host runs only the images whose digests the release published

D4 compared digests by hand, after the fact: `make deployed` ran after `make up` had migrated the database and
replaced the containers, and the tag in `.env` was resolved again on any later pull. A tag moved in the registry
ran unnoticed unless someone read the digests. The owner's decision of 2026-12-18: no Pulse image runs, and no
migration starts, unless its digest is the one the release published.

Where a host reads the expected digests:

| Option | Gives | Costs |
| --- | --- | --- |
| The release page's _Images_ table | already written | editable after publishing, so not trusted metadata; Markdown parsed on the host |
| A file in the tagged tree | the checkout holds it | impossible: the digests exist only after the tag's build |
| Signatures or attestations of the images | strongest | signing is acksession's (the owner, 2026-12-16); a new tool on the host |
| **The release's `release-images.txt` (amendment above), fetched with `curl` over HTTPS** (chosen) | locked once published; written from the digests `promote` tagged, never typed | one file per release; releases before it need another source (v0.2.0, below); the trust is GitHub's TLS and immutable releases |

How the host runs exactly those images:

| Option | Gives | Costs |
| --- | --- | --- |
| Tag in `.env`, verified once, then the local image | no new file | the tag is resolved again on any pull or after a prune |
| Digests typed into `.env` (D4's rejected option) | Compose sees them everywhere | two values typed per upgrade and rollback; a stale digest under a new `PULSE_VERSION` runs the old image under the new name |
| **The verified digests recorded on the host in `.release-images` and handed to Compose by `deploy/release compose`; the overlay requires them** (chosen) | nothing typed; every image runs as `name:tag@sha256:…`, resolved by digest; a rollback to a release verified before needs no network | one script; every hand-typed Compose command of the docs changes |

`deploy/release` (POSIX `sh`), typed in the checkout's root folder:

- `verify`: reads `PULSE_VERSION`, `PULSE_BACKUP_VERSION` and `PULSE_REGISTRY` as the Makefile does (the
  environment, else `.env`) and refuses a version that is not a tag before it goes into a URL or a command. For
  `pulse` at `PULSE_VERSION` and `pulse-backup` at `PULSE_BACKUP_VERSION` (else `PULSE_VERSION`) it takes the
  digest from `deploy/releases-without-metadata.txt` when the version is listed there, else from
  `https://github.com/<origin's owner/repo>/releases/download/<version>/release-images.txt`, which must say
  `version <that version>` and hold one well-formed line for the image. It pulls `<registry>/<image>@<digest>`
  (the image's name in the record since the last amendment below, or the mirror's)
  (Docker checks the bytes against the digest), then the tag, whose `RepoDigests` must hold that reference. Only
  when both images pass are they written to `.release-images` (in `.gitignore`, mode 644, no secret; a temporary
  file, then `mv`), one `<version> <image> <name> <digest>` line each, kept across versions. It starts, stops and migrates
  nothing, and never writes `.env`.
- `compose <arguments>`: runs `verify` first when a needed pair is not recorded, exports `PULSE_DIGEST`,
  `PULSE_BACKUP_DIGEST` and the versions it verified (an exported value wins over `.env` in Compose), then
  `exec docker compose -f compose.yaml -f compose.release.yaml <arguments>`.
- Any failure exits 1 with one sentence naming the image, version and cause, ending
  `not upgrading; nothing was started or migrated`.

`compose.release.yaml` names each Pulse image `…/pulse:${PULSE_VERSION:?…}@${PULSE_DIGEST:?…}` (and
`PULSE_BACKUP_DIGEST` for `backup`), so a bare `docker compose -f compose.yaml -f compose.release.yaml` fails at
interpolation before it does anything. The Makefile's release mode runs `deploy/release compose` as its `STACK`,
so every target that starts, runs or migrates the release's containers verifies first when it must, and
`loadtest-up` and `loadtest-seed`, which would run an `api` built from the checkout in the release's project, refuse; `make verify-release` runs the check alone, before an upgrade or a
rollback. `make deployed` stays, now an after-the-fact look.

v0.2.0 published no asset. `deploy/releases-without-metadata.txt` holds its one line,
`v0.2.0 pulse sha256:e22ca5ac…`, copied from its release run's log (Actions run 48690279953) and checked against
the registry's tag; a test keeps the list closed. v0.2.0 published no `pulse-backup`, so a rollback to it keeps
`PULSE_BACKUP_VERSION` at the newer release, verified from that release's asset.

CI's `compose` job runs every Compose command through `deploy/release compose`. On a pull request it pushes the two
images it built to a registry of its own (`registry:2`, pinned by digest), reads their digests from it, removes the
local copies and records the digests under `v0.0.0-ci`, a tag the registry does not have: Compose pulls by digest,
as it does a release's candidates, which are recorded from their references.

Trade-offs:
- The host needs `curl` and GitHub at every first run of a version. A rollback to a release verified before works
  offline; one never verified on that host needs the network.
- The checkout's `origin` decides whose releases are read: a fork or a mirror reads its own. `docs/DEPLOY.md`
  says to clone from the repository the releases are published in.
- Since 2026-12-25 a ruleset lets only admins create `v*` tags, so only an admin can start a release; an admin can edit
  or delete the ruleset. Once the tag exists, anyone with write access can publish or edit its release, with an asset of
  their own, until `release.yml` has published it.
- Images copied to another registry must keep their tags (`docker buildx imagetools create --tag` does): the tag
  check refuses a copy without them.
- Every hand-typed Compose command in the docs is `deploy/release compose …`; an operator's own scripts that call
  `docker compose -f compose.yaml -f compose.release.yaml` stop working at the first release with this change
  (its commit is marked breaking).
- A checkout from before this change (v0.2.0's) verifies nothing; it is kept only on a host that still runs v0.2.0.

When to revisit:
- acksession signs the images or their provenance: `verify` checks the signature (`cosign verify`,
  `gh attestation verify`) instead of fetching the asset, and the asset becomes a convenience.
- Immutable releases are turned off, or the repository moves where they are not available: the asset is then as
  editable as the page, and verification trusts nothing more than the tag did.
- acksession runs Pulse on another platform than Compose: the platform's own digest pinning (a Kubernetes image
  reference by digest, an admission policy) replaces `deploy/release`.
- A host must install a release with GitHub unreachable: the asset is copied to the host beforehand and read from a
  file.

## Amended 2026-12-18: the weekly scan runs in its own workflow and reports through issues

D8's two jobs ran inside `ci.yml`. A red scheduled `ci.yml` run could be any of its jobs; one Grype step failed the
same way on a finding and on a database download error, and a failed pull failed the job too, so red never said
whether anything was found. GitHub e-mails a scheduled run's failure only to whoever last changed its `cron` line,
which after handover is nobody. The jobs had no recorded run (they were added after the last scheduled one).

Where the scan runs:

| Option | Gives | Costs |
| --- | --- | --- |
| Keep the jobs in `ci.yml` and add a report job there | fewer files | a red scheduled run stays ambiguous; `issues: write` in the workflow every pull request runs; a dispatch of `ci.yml` scans too |
| **`.github/workflows/image-scan.yml`, on `schedule` (Mondays 05:23 UTC) and `workflow_dispatch` with a `report` input, off by default** (chosen) | a red run means the scan; `issues: write` lives in a workflow no pull request starts; `ci.yml` keeps its own weekly run for the rest of CI | one more workflow |

How a result is told apart: each image's `scan` job pulls it and runs the same Grype action as before (`.grype.yaml`,
fixed only, High and above, `fail-build`), both with `continue-on-error`, the report as JSON. `python
.github/image_scan.py classify` then reads both outcomes and the report: a failed pull is _could not pull_; Grype
red with at least one High or Critical match that has a fix is _findings_; Grype red otherwise, or green with no
readable report, or skipped, is _could not scan_; Grype green with its report is _clean_. That step decides the
job's colour and has no `continue-on-error`: a scan that did not finish is never green and never reported clean.
Grype's verdict stays its own; the classification only says why it was red. A failed `list` job, or one that lists
nothing, is _could not list_, and an image with no result is _could not scan_.

Which third-party images: those of the scanned release's own `compose.yaml`, read from its tag (`python
.github/image_scan.py images`), since a host runs the checkout of that tag (docs/DEPLOY.md). D8 read `main`'s, which
scanned an image no host ran yet (caddy, absent at v0.2.0) and would call a merged digest pull request clean while
every host still ran the old digest. Now a fix in `compose.yaml` counts once a PATCH release carries it.

How it reports:

| Option | Gives | Costs |
| --- | --- | --- |
| The red run only (before) | nothing new | the `cron` line's last editor is told, after handover nobody; findings and failures look alike |
| One issue per vulnerability | precise | dozens of issues from one upstream image |
| One issue per image and class | each image tracked | up to twelve issues; a new release changes the image's tag, so its issue's identity |
| **One issue per class, matched by its exact title and the label `image-scan`: _fixable vulnerabilities in what production runs_, and _could not complete_** (chosen) | at most two open; "found something" is never mixed with "could not look"; each week comments on the same issue instead of opening another | a person reads the per-image list inside it, and closes it once a later run is clean |
| SARIF to code scanning | findings in the Security tab | needs GitHub Code Security on a private repository, which is paid (ADR 0043): rejected |

The `report` job runs on the schedule, or on demand with `report`, only when `list` or a `scan` job failed. It is
the only job in the repository with `issues: write` (a test holds it). It creates the label if missing, lists the
open issues with it, and comments on the oldest with the exact title or creates the issue; it never closes or edits
one, and says in the run's summary when more than one is open. `gh` is called with argument lists, bodies go by
file. A body gives the run's link, the release scanned and, per image, what was found or which step failed; for
findings a table of id, severity, package, installed and fixed versions, type and advisory URL, 50 rows an image
then a count, the body cut at the last line break before 60,000 characters. Every value is stripped of backticks,
`|` and control characters and put in a code span, so a package name cannot mention anyone, link or break the table;
the `scan` job's log prints each value the same way, so none can start a workflow command (`::add-mask::`, say). Grype's raw output, paths
inside images and secrets never reach an issue; what does is published advisory data. Release-time scanning is
unchanged: `ci` and `backup` still gate every candidate.

Trade-offs: issues are as public as the repository; watching issues is how anyone is told; a run on demand reports
only with `report` ticked, so a person checking a fix does not comment on the issue; an upstream finding Pulse
cannot fix comments every week until upstream ships a fix.

When to revisit: acksession sets a time to fix shorter than a week for a fixable Critical, or one is found in the
running release more than 3 days after its advisory (then a daily schedule); acksession wants findings in its own
tracker or paging (then the `report` job's `gh` calls are the one place to change); the repository turns private
with GitHub Code Security (then SARIF beside the issues); or the issues are ignored for weeks (then who watches them
is the question, not the tool).

## Amended 2026-12-18: each image's name comes from its release's record

The image names held the account the repository is under: the default of `PULSE_REGISTRY` in
`compose.release.yaml`, `deploy/release` and `.env.production.example`, the docs, and the weekly scan's
`ghcr.io/${{ github.repository_owner }}`, which GitHub does not lowercase although ghcr.io requires it. GitHub
redirects git and release URLs after a transfer, but container packages belong to the account and stay where they
are. So after a move every host whose `.env` left `PULSE_REGISTRY` out would look for the next release under the
old account, and CI's `compat` drill for the last one under the new account; both would fail.

| Option | What a transfer changes | Gives | Costs |
| --- | --- | --- | --- |
| One default in one file (`deploy/release`) | that line, then a release | the smallest change | someone must remember the line; until the next release, hosts look in the old account; a rollback across the move takes the wrong one; CI's `compat` stays red until a release exists under the new account |
| The owner of the checkout's `origin`, lowercased | `git remote set-url` on each host | nothing to edit | releases published before the move resolve to the new account, so rolling back fails unless every old image is copied there; ties the registry to the git host |
| **Each release's record names its images** (chosen) | nothing | rollback across a move works; a mirror works as before; CI pulls the last release by digest, not by tag | the record's format and `deploy/releases-without-metadata.txt` gain the name; the old packages stay while any host runs a release published there |

The image's name is a fact about a release, and `release-images.txt` already publishes it, locked, next to the
digest. `deploy/release` takes `pulse ghcr.io/<owner>/pulse sha256:…` from that file (for v0.2.0, from
`deploy/releases-without-metadata.txt`, now `<version> <image> <name> <digest>`), requires the name to be lower
case, without `..` or `//`, and to end in `/<image>`, and records `<version> <image> <name> <digest>` in
`.release-images`; a line without the name is verified again. `compose` exports `PULSE_IMAGE` and
`PULSE_BACKUP_IMAGE`, separately because `PULSE_BACKUP_VERSION` can name another release, published under another
account. `compose.release.yaml` requires both and has no default. `PULSE_REGISTRY` keeps its meaning only for a
mirror: when set, both images are pulled from `<PULSE_REGISTRY>/<image>`, and the tag is checked there as before.
CI's `compat` drill and the weekly scan take the last release's `pulse` and `pulse-backup` from the same record,
through `.github/released_image.py` (`gh release download`, the job's own token), and pull them by digest.
`tests/test_project_files.py` fails on any `ghcr.io/<name>/pulse` or `github.com/<name>/pulse` in a tracked file,
except `acme` and `globex` in tests and the v0.2.0 record, `deploy/releases-without-metadata.txt`.

A name taken from the record adds nothing that write access to the repository does not already give: the bytes
are pinned by `@sha256`, and the registry's tag is checked where the record says. The trust stays GitHub's TLS, immutable releases and the checkout's `origin`.

Trade-offs: a transfer still needs `git remote set-url` on each host once GitHub's redirect ends (docs/DEPLOY.md,
_To do at handover_); the old account's packages must stay while any host runs a release published there; and a
private repository stops `deploy/release`, which reads `release-images.txt` without a login, until it can send a
token (docs/HANDOVER.md).

When to revisit: the repository turns private (then `deploy/release` sends a read-only token for the asset); the
images move to a registry outside GitHub for every release (then `release.yml` publishes there and the record names
it, with nothing else to change); or a release must be pulled from somewhere its record does not name, other than a
mirror.

## Amended 2026-12-25: a version's tag never moves

`promote` wrote its tags without reading them, and `notes` refused a changed release only afterwards. _Re-run all
jobs_ on a finished release builds again, and a second build has other digests: `promote` moved `vX.Y.Z` and `latest`
on both images to it, then `notes` failed. Every host then refused that version, because the tag no longer named the
digest in its `release-images.txt`. A published release could no longer be installed.

`promote` now runs `.github/promote_images.py`. It reads every tag of both images before it writes one:

| Tag | Names nothing | Names this run's digest | Names another digest |
| --- | --- | --- | --- |
| `vX.Y.Z`, `vX.Y.Z-rc.N` | written | left | refused, nothing changed on either image |
| `latest` (full releases only) | written | left | moved if that image is an older full release; left if a newer one; refused if its version cannot be told or is this one |

- **Order**: the version's tag on both images, then `latest` on both. `latest` never names a release that is half
  tagged.
- **Partial runs**: a run that died anywhere is completed by _Re-run failed jobs_, which hands over the same digests.
- **A registry error is never "no tag"**: only buildx's exact `ERROR: <tag>: not found` is. A refused login, a rate
  limit, a 5xx or any wording a later buildx might use stops the job before a write.
- **`latest`'s version** is the image's `org.opencontainers.image.version` label, which `metadata-action` sets from the
  git tag. Before, running an old release's `promote` again moved `latest` back to it.
- **The tags** come from the git tag in the script, no longer from `metadata-action`: the same rule as
  `release_notes.py`, tested without a registry (`tests/test_promote_images.py`).

What a rebuilt version should do:

| Option | Gives | Costs |
| --- | --- | --- |
| Move the tag (before) | a re-run is green | a published version changes, and hosts refuse it |
| Keep the tag's digest and publish that instead | _Re-run all jobs_ completes a release | what is published is not what this run tested; two builds under one git tag |
| **Refuse, with nothing changed** (chosen) | a tag means one digest for ever; the published release stays installable | a version whose first run died between `promote` and `notes`, and was then rebuilt, is spent: the next number is released |

Two runs at once: `concurrency: release` is what keeps them apart. A writer outside this workflow (a person with
package write) is another matter, because the registry has no "write only if unchanged". What `promote` sees of one:

| The other writer moves a tag | Result |
| --- | --- |
| after the judgement, before this run's write | seen: each tag is read again just before its write. The job fails, the tag is left |
| between that last read and the write, a moment | **not seen**: the tag is overwritten and the job is green |
| after the write, before the last read-back | seen: the job fails, `notes` publishes nothing |
| later | not seen here; each host refuses the tag (`deploy/release verify`) |

A registry that never answers is a refusal after 60 seconds, and the job ends after 15 minutes at most: it holds the
`release` group, so no other release can run meanwhile. `promote`'s buildx is pinned, since "no tag" is read from its
words and a rehearsal does not run the script.

The rule starts with the first tag that contains it: GitHub re-runs a run with its own commit's workflow. v0.2.0's
moves its tags without a check, and can be run again until about 2027-01-10 (README, _Cutting one_, step 3).

GitHub refuses to move or delete a pushed `v*` tag, for everyone, since 2026-12-25. A number whose release failed is
therefore spent: it is listed in `.github/withdrawn_releases.txt`, so `compat` stops taking it for the last release,
and the next number is released.

When to revisit:
- GitHub's registry offers tags that cannot be changed: turn them on for `v*`, and keep the check for its message.
- A multi-platform image (_an arm64 host_, above): buildx then lists an image per platform and the label cannot be
  read as it is now. Until that is changed, `promote` refuses the release after the first such one, writing nothing.
- A fix has to be released for an older line, below the newest release: `latest` rightly stays, but the page's
  _Images_ table (`release_notes.py`) would still list it.

## Amended 2026-12-26: Postgres's shared memory

Postgres keeps two things in `/dev/shm`, and Docker gives a container 64 MB of it whatever the host has:

- the statistics of every table, index and sequence somebody used, in every database, for as long as the relation
  exists. A schema per organization makes them grow with each organization;
- the memory parallel queries share, and that of a `VACUUM` typed by hand on a table with two indexes or more
  (autovacuum's is not there), until each ends.

A load test with 19 databases of 101 organizations crashed the server: a segmentation fault, every connection
dropped, about a minute of recovery.

### Measured

2026-12-26, `compose.yaml`'s image and settings (Postgres 16.16), 100 organizations made by `create_organization`'s
code, then copies of that database with every relation read once:

- One organization has 135 relations: 22 tables, 77 indexes, 20 sequences, and 8 TOAST tables with their indexes.
- A relation takes about 300 bytes, so an organization about 40 KB.
- Postgres takes the memory in segments: two of 1 MB, two of 2 MB, two of 4 MB and so on. It asks for the next one
  when the last is full:

| Segments together | Relations they hold | Organizations | The next segment |
| --- | --- | --- | --- |
| 62 MB | 219,000 (measured) | 1,600 | 32 MB: **does not fit in 64 MB** |
| 94 MB | 343,000 (measured) | 2,500 | 32 MB |
| 126 MB | 440,000 | 3,200 | 64 MB |
| 190 MB | 660,000 | 4,900 | 64 MB |
| 254 MB | 890,000 | 6,500 | 128 MB: does not fit in 256 MB |

The last three rows are computed at 300 bytes. Organizations are for one database; `make restore` keeps the old one
beside the new until `make restore-done`, and `make restore-check` holds a second while it runs, so halve them
there.

These are the statistics alone. A backup's `pg_dump` needs 30 MB more while it runs, so with 64 MB the backups fail first,
from about 750 organizations (computed: 30 MB of statistics and 30 MB), as many as beat's tick bears (ADR 0026).
Measured 2026-12-27 with 1,000 organizations: 46 MB of statistics; the dump failed 3 of 3 times with 64 MB and passed
3 of 3 with 256 MB. With 256 MB and the dump, about 4,900 organizations fit (computed, if
the dump's 30 MB does not grow with them: it was measured at 1,000 only).

- When the segment does not fit, a statement fails with `could not resize shared memory segment`, and one of the next
  ones crashes the server. Recovery empties the statistics, and they grow again.
- A server stopped with more statistics than its `/dev/shm` holds does not start again (64 MB, 128 MB of statistics).
- Dropping a database leaves its segments to Postgres, not to the host.

What else asks for the memory, at its peak:

| Statement | Shared memory |
| --- | --- |
| a parallel scan | 0.4 MB |
| a parallel hash join (`work_mem` 4 MB, two workers) | 21 MB; four at once 70 MB |
| a backup's `pg_dump`, 1,000 organizations | 30 MB |
| `VACUUM` by hand, a table of 570 MB | 64 MB (`maintenance_work_mem`): with Docker's 64 MB it failed, with 27% of them used |

### Options

| Option | Gives | Costs |
| --- | --- | --- |
| **`shm_size: 256m`** (chosen) | the statistics of 1,210 organizations (what a dump's locks allow, ADR 0029, amended 2026-12-26) and of a restored copy, 126 MB at most, with a dump, a `VACUUM` by hand and a hash join at the same time | up to 256 MB of the host's memory, only as it fills: 1 MB on a new installation. Postgres's container is recreated once |
| `shm_size: 128m` | the same statistics | nothing left for the rest |
| `shm_size: 1g` | room far past the other limits | on the documented 4 GB host the memory limits already add up to 2,944 MiB (3,328 with the proxy), and Postgres peaked at 1.2 GB: past 4 GB if all peak together, though each limit is about twice its measured peak. The more this may take, the nearer the host's out-of-memory killer |
| `dynamic_shared_memory_type=sysv` | no 64 MB limit | no limit at all, and `df` no longer shows it |
| `dynamic_shared_memory_type=mmap` | no limit but the disk | Postgres's documentation discourages it: the pages are written to disk again and again |
| `min_dynamic_shared_memory` | room for parallel queries | reserved at start, still a fixed number, and in memory `df` does not show |
| `track_counts=off` | no statistics | autovacuum stops working |

Not an `.env` setting: other limits come first. A dump's locks are the first, at about 600 organizations (half of the
lock table, the signal to raise it) and 1,210 (the dump fails); beat's tick is next, at about 750.

`backup` runs Postgres's client programs only, so its 64 MB hold nothing; every restore runs inside `postgres`.

Postgres's maintainers fixed a crash of this kind on 2026-11-24, for version 15 and later
([commit message](https://www.postgresql.org/message-id/E1xVhC2-000000005yg-463f@gemulon.postgresql.org)); 16.16
still crashes. With the fix a full `/dev/shm` would still refuse statements, so the size is needed either way.

### When to revisit

- `df` shows more than half of it used (DEBUGGING.md, _Postgres's shared memory fills up_): the next segments are the
  last that fit.
- The tenant schema gains tables or indexes: each relation adds 300 bytes per organization.
- `work_mem`, `maintenance_work_mem` or `max_parallel_workers_per_gather` is raised: each raises what one statement
  takes here.
- `WEB_CONCURRENCY` or `PULSE_WORKER_CONCURRENCY` is raised: more statements can run at once, and nothing caps their
  total. Parallel hash joins on a small database: 16 at once took 222 MB, and of 32 at once 9 failed. A failed one gets
  the error and the server goes on, unless the statistics need a segment at that moment. The defaults do not reach
  16 at once. Whether a query of Pulse is ever planned as a parallel hash join was not checked: `EXPLAIN` the reports
  and the roll-up on a large organization first.
- Postgres gets a memory limit: `/dev/shm` counts towards it.


## Amended 2026-12-26: slow clients

A gunicorn sync worker reads a request's body and sends its answer itself, and does nothing else meanwhile. Two
workers are the default. Two clients that did not finish a body, or did not read a large answer, kept every other
request waiting: `GET /health` was answered after 59 seconds through the shipped proxy, when gunicorn had killed both
workers. No login is needed, and a rate limit does not help, since two requests are enough.

| Where slow clients wait | Gives | Costs |
| --- | --- | --- |
| **In the proxy, with a size and a time limit** (chosen) | a worker sees complete requests only; a few lines of `deploy/Caddyfile`; what [gunicorn's documentation](https://gunicorn.org/deploy/) asks for with sync workers | the proxy's memory, measured below; an operator's own proxy must do it too |
| In more gunicorn threads (`gthread`) | several requests per process | a thread per slow client: the same stop at 8 or 20 requests instead of 2; Pulse was never run with threads |
| In an asynchronous worker (gevent) | thousands of slow clients for little memory | patches the standard library under psycopg and Celery's client; argon2 still blocks a whole process |
| A size or time limit only | nothing kept in memory | a small body never finished still holds a worker, for as long as the limit |

**Bodies.** Caddy reads the whole body before it calls the api (`request_buffers`), refuses more than `max_size` with
413, and gives up after `read_body`.

| Number | From |
| --- | --- |
| `max_size` 64 KiB | the longest body `docs/openapi.yaml` allows is 29 KB (a destination, every character escaped to 12 bytes). A monitor's `assertions` can add 12 KB, as they are limited to 2,048 bytes ([ADR 0023](0023-json-assertions.md)). The rest is room for new fields: `tests/test_project_files.py` fails when a documented body passes half the limit |
| `request_buffers` 65 KiB | above `max_size`: a body as long as the buffer is passed on before its end is seen |
| `read_body` 30 s | the longest documented body at 1 KB a second. Assumed: no client of an API is slower. Apache's default asks for 500 bytes a second. The check: a person whose request ends in 499 after 30 seconds |

Headers need nothing here: Caddy 2.11 gives them 60 seconds and 16 KiB, and calls the api only once they are complete.

**Answers.** Caddy takes up to 2 MiB of an answer from the api at once (`response_buffers`). A longer one would keep its
worker until its client has read the rest, so it needs a place first (_Larger answers_, below).

| Number | From |
| --- | --- |
| `response_buffers` 2 MiB | the largest answer an organization can make on purpose is a page of 100 monitors, every text at its limit in characters an answer writes as 6 bytes: 1.67 MB. `tests/monitors/test_largest_page.py` builds one and fails when a page passes the buffer, or when a new field is not in it. At 1 MiB, 20 unread pages kept `/health` waiting for 16.4 s; at 2 MiB, 0.1 s |
| `write_idle` 15 s | for each part of about 300 KB, not for the whole answer: an answer over 650 KB is cut for a client that takes less than about 20 KB a second (whole at 20, cut at 15), a smaller one arrives at 10. Assumed: no reader of so long an answer is slower. It starts with the answer, so a "check now" that takes 30 s passes (tried). Without it, what nobody reads stays in memory for `write` |
| `write` 2 minutes | the longest a request may take: 30 seconds for its body, 60 for gunicorn's answer, 30 to read it |

**Larger answers.** No limit on monitors keeps an answer under 2 MiB. An answer over 2,000,000 bytes, which leaves 97 KB
for its headers, takes one of the places for requests that wait ([ADR 0010](0010-check-deadline.md)) until gunicorn has
sent it or given up (`core/large_answers.py`). With none free it is a 429 with `Retry-After: 5` and `limit`
`large_answers_at_once`, and a log line `large_answer_refused`. A streamed answer would count as large, as its length is
not known; Pulse has none.

| For answers the proxy cannot take whole | Gives | Costs |
| --- | --- | --- |
| **A place while it is sent** (chosen) | a slow reader never holds the last worker | while one is read slowly, the next is refused, and so are a "check now", a slow lookup and a long reliability report; it does not limit the time or memory to make the answer |
| A larger buffer | a larger customer | the proxy's memory for every connection, and the same stop one step further |
| A limit on public monitors, or pages | no such answer | a change of the public API; right once a customer comes near (below) |

| An answer passes 2,000,000 bytes at about | bytes per monitor |
| --- | --- |
| 2,300 monitors on the status page, three incidents each | 843 |
| 6,500, no incidents, names of 95 characters | 304 |
| 8,800, no incidents, short names | 227 |

The place is given back when the answer was sent, when the reader is dropped or the sending fails, and with the database
connection when the process is killed (0.5 s later, tried). gunicorn waits up to 2 seconds for the proxy after sending;
that is inside the place too. The answer is made before its size is known, so the work of a refused one is spent.

Measured on the image, two processes, worst wait of `/health`:

| Unread | before | after |
| --- | --- | --- |
| 20 status pages of 2.4 to 2.7 MB | 19.5 s | 1.3 s |
| 40 | 39.7 s | 1.7 s |
| 40, during a "check now" that hangs | | 1.9 s |

**The docs.** Swagger UI's script is 1.6 MB and `/schema` 640 KB, and both are open to anyone. The proxy takes them whole
like the rest, but only while fewer than 20 requests are in progress (`unhealthy_request_count`, which counts all of the
api's); then `/docs`, `/schema` and `/static/` wait up to 5 seconds and answer 503. 20 is three browsers loading at once,
at up to 6 connections each.

| For the docs' files | Gives | Costs |
| --- | --- | --- |
| **Whole, up to 20 requests in progress** (chosen) | 400 clients that read nothing take 104 MiB, and no worker | the docs answer 503 while they, or many other requests, are in progress |
| Whole, without a count | the docs go on | the same 400 stop the proxy, on every installation |
| One connection to the api, not buffered | 46 MiB | one unread script holds a worker for 15 s, and the next one after it: beside a "check now" that hung, `/health` waited 13 s. Now 0.1 s |
| Served by Caddy from a volume | no worker at all | the image's files copied at every upgrade, and a volume that can be out of date |

**HTTP/1.1 only.** What fills the proxy's memory is requests in flight, and over HTTP/2 one connection carries up to 250.
Caddy has no option that limits them, nor connections. A firewall's limit on connections, the usual remedy, then
limits nothing.

| Option | Gives | Costs |
| --- | --- | --- |
| **HTTP/2 off** (chosen) | one connection, one request: a limit per address holds | the docs page loads in 1.9 s instead of 1.1 to 1.5; nothing for API calls (both below) |
| HTTP/2 on, more memory | nothing changes for clients | a few connections more reach any limit: 12 took 256 MB |
| Smaller request buffers | a third more requests in the same memory, at 48 KiB | no room for new fields; the same few connections |
| Another proxy, or one built with a limit on streams | HTTP/2 and a limit | a second product to learn, or an image of Pulse's own to keep patched |

What a client loses, measured with 80 ms of added delay, three runs each:

| | HTTP/1.1 | HTTP/2 |
| --- | --- | --- |
| 20 requests, one after another | 1.82 to 1.91 s | 1.83 to 1.84 s |
| 20 status pages, 6 at a time | 0.51 to 0.54 s | 0.50 to 0.52 s |
| the docs page and its files, first visit | 1.89 to 1.94 s | 1.11 to 1.48 s |

**The proxy's memory** is 384 MB (`PULSE_PROXY_MEMORY`), a limit and not a reservation: in ordinary use it takes about 53.
The limit, the kernel's buffers and the connections of one address that [DEPLOY.md](../DEPLOY.md) advises for the firewall
are chosen together, so that a quarter stays free with every connection at its worst.

What the kernel holds for a connection counts in the container's memory limit. Linux allows several MiB each, and how much
of it an unread answer takes differs between hosts: 44 KB on one, 1.5 MB on CI's. So `compose.yaml` allows the proxy
512 KiB to send (`net.ipv4.tcp_wmem`) and 128 KiB to receive (`net.ipv4.tcp_rmem`). A connection then takes at most
2 + 0.5 + 0.13 MiB, and Caddy 20 MiB: 217 MiB for 75. Measured, once each on a shared machine, with pages of 1.94 MB
unread, clients that go on sending, and a kernel that takes all it may:

| Connections | Peak at 384 MB | |
| --- | --- | --- |
| 64 | 225 MiB | |
| **75** (advised) | 273 MiB | 29% free |
| 100 | 351 MiB | 9% free |
| 200 | at the limit | held, `/health` in 0.1 s |

The measured peak is a quarter above the sum: the rest is Go's, which gives memory back late. With Linux's own maximum,
200 unread scripts stopped a proxy of 256 MB, and 100 pages of 1.67 MB too.

The smaller buffers cost a client 80 ms away about 0.15 s on the docs page and nothing on a page of 1 MB (0.74 s). With
256 KiB to send, the page took 0.82 to 0.89 s.

**Known limits**:

- The place is shared, by every organization. Somebody who reads a large answer slowly makes other large answers, "check
  now", slow lookups and long reliability reports answer 429, and an organization whose lookup was refused then looks nothing up for 5 s
  ([ADR 0015](0015-ssrf-guard.md)). Each of those makes large answers answer 429 too.
  It no longer stops the API. It takes an installation with an answer over 2,000,000 bytes (the table above).
- Making large answers costs time and memory, also when they are refused. With 30,000 public monitors, 40 clients that
  read the status page normally had API processes killed for memory; with 16,000, none was, and `/health` waited 10.4 s.
- With `WEB_CONCURRENCY=1` a large answer, like a "check now", stops the API until it ends.
- Port 80 only redirects, but its connections count in the same memory: 75 with unfinished headers took about 5 MiB, 4,000
  took 226. The firewall's rule covers both ports, 75 connections each.
- Pulse sets no limit on connections itself. Without one in front, a client that keeps hundreds of full requests open
  stops the proxy, and everything behind it, until Docker has started it again.
- Many machines together are a network's work, not Pulse's.

**Errors** of the proxy itself (413, 502 while the api is down, and the docs' 503) are JSON, as the API's are
(`handle_errors`).

CI's `compose` job runs `.github/slow_client_smoke.py` against the shipped proxy. Taking out the place, or any one of the
settings above but `write`, `lb_try_duration`, the kernel's and the 384 MB, makes it fail; `tests/test_project_files.py`
holds those.

When to revisit:
- `proxy` is killed for memory (DEBUGGING.md, _A container was killed for its memory_), or its peak passes 192 MB in
  ordinary use: raise `PULSE_PROXY_MEMORY`, or put a proxy that buffers on disk in front.
- A browser application makes many requests at once from far away, or Caddy gains a limit on HTTP/2 streams: turn HTTP/2
  on again, with that limit.
- `large_answer_refused` in the logs: a customer has reached the table above. Give that answer pages.
- An endpoint takes files or lists of objects: its own limits, by path.
- Pulse moves to an asynchronous server: it can then wait for slow clients itself.
