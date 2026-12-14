# 53. Deployment artefact: images built once and promoted, one Compose host as the reference

- Status: D1 to D4 accepted and built, 2026-12-14. D5 to D9 proposed, built in the next pull request
  (production overlay, TLS proxy, `docs/DEPLOY.md`). D10 waits for two releases that carry the artefact.
- Date: 2026-12-14
- Amends: [ADR 0020](0020-ci-and-releases.md) (releases are promoted, not rebuilt),
  [ADR 0029](0029-backups.md) (where a release host's `backup` comes from),
  [ADR 0043](0043-supply-chain-checks.md) (the backup image is published and attested).
- Builds on: [ADR 0041](0041-releases-that-stay-compatible.md) (migrate first, the release drill),
  [ADR 0042](0042-production-defaults-on-one-compose-host.md) (one Compose host).

## Context

acksession must install, upgrade and roll back Pulse by following a document, running exactly the images CI
tested, without a developer. Before this decision:

- `release.yml` ran `ci.yml`, which built and tested `pulse:ci`, then its `publish` job built the image again and
  pushed that second build. ADR 0020 and ADR 0043 both named promotion as the next move.
- The backup image was never published. `compose.release.yaml` swapped only api, worker and beat to the registry,
  so a production host built `backup/` itself, running `apt-get upgrade` at deploy time: the container that holds
  every dump and the database login ran bytes CI never scanned.
- Nothing recorded which digest a tag named, so a tag overwritten in the registry would go unnoticed.

Where Pulse runs is acksession's decision and is not made (Production readiness, "Where Pulse runs").

## Decisions

### D1. Reference platform: one Linux host with Docker Compose

| Option | Gives | Costs |
| --- | --- | --- |
| **One VM, Compose** (chosen) | the path ADR 0042 hardened and CI's `compose` job tests; no cluster to run; fits an RTO of 4 h and no HA in v1; needs no SRE team | one host is a single point of failure; vertical scaling only |
| A managed container service (ECS, Cloud Run, Azure Container Apps) | the provider restarts and patches | a cloud account and costs only acksession can choose; beat, migrate-first and the backup volume need platform work |
| Kubernetes (a Helm chart) | probes, rolling updates | a cluster to operate; deferred by the owner's brief unless justified |

D2 to D4 carry over to any platform: they are about the images, not where they run. Built before the platform
decision on this recommendation; the owner confirms it and acksession decides.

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
the run's summary). Only `build` and `promote` hold `packages: write`; `ci`, which runs the tests and third-party
scanners, reads only. `concurrency: release` with no cancelling: two tags promote one after the other.

In `ci.yml`, each job that built an image (`ci`, `backup`, `compat`, `compose`) pulls the input instead when it is
set, by digest only (a tag fails the step), and tags it under the local name it used before. Every later step,
the Grype gates included, is unchanged and runs on the candidate. Without inputs the jobs build as before.

`release.yml` also runs on `workflow_dispatch`: a rehearsal that builds, pushes untagged candidates and tests
them. The tag check is skipped (a step condition, so `build` still runs) and `promote` runs only on a pushed tag.
`build` runs on a dispatch from `main` only (the owner's decision, 2026-12-14), so a rehearsal never pushes a branch's
unreviewed images. A pushed tag still builds and pushes the commit it names, wherever it is: what keeps unreviewed code
out of the packages is the release procedure (tag a commit on `main`) and who may push tags (the repository's
writers); see Known limits. GitHub keeps one waiting run per concurrency group, so a third run cancels the waiting one; nothing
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

| Option | Gives | Costs |
| --- | --- | --- |
| Deploy by tag only (before) | simple | a tag can be overwritten by anyone with package write, and nothing notices |
| `.env` pins `@sha256:` | the registry cannot swap the image | the digest exists only after the tag; two more values per upgrade; CI's PR runs have no registry digest |
| **Tag in `.env`; digests in the release notes; the host compares** (chosen) | a swap is caught at the step that matters, through another trust path (the Actions run and the notes, not the registry) | a comparison by hand |

The release notes get an _Images_ section copied from `promote`'s summary. `make deployed` prints, read-only, the
image and registry digest of api, worker, beat and backup (`docker inspect` of each container's image);
_Running one_ compares them with the notes.

### D5 to D9 (proposed, next pull request)

The production overlay (memory limits, the worker's concurrency, api and worker off `pulse-targets`), Caddy as the
TLS proxy in profile `proxy`, the `.env` mode check in `make deploy-check`, a weekly scan of the released images and
of the upstream postgres, redis and caddy images, and `docs/DEPLOY.md` as the operator's one procedure. Each is
recorded here with its options when it is built.

### D10. A timed drill on staging

A fresh VM, a new user, the operator document only: first deployment of release A, upgrade to B with at least one
migration, rollback to A, each step timed, recorded in the document's "Tried on" table. The earliest pair carrying
the artefact is v0.3.0 and v0.4.0-rc.1. Where and when is the owner's.

## Consequences

- What a host runs is the image CI tested, byte for byte, for both images.
- A failed release leaves untagged candidates in the registry; they are deleted by hand.
- The first real run of `build` and `promote` is the next tag, unless the owner runs the rehearsal first.
- A host on a checkout from before this pulls `pulse-backup` at its first upgrade; the `backups` volume is kept.
- Rolling back to v0.2.0 needs `PULSE_BACKUP_VERSION` set to the release being left.

## Known limits

- Digests are compared by hand at deploy; a tag swapped in the registry is caught only there. Attestations stay
  unsigned (ADR 0043).
- Released images age: a base-image fix reaches production only with a PATCH release.
- Untagged candidates from failed releases stay until deleted by hand.
- A tag pushed on a commit outside `main` publishes that commit's images. Nothing in the workflow checks where the
  tagged commit is; the release procedure and the repository's write access do. Signal to revisit: a second person
  who may push tags, or a tag protection rule.
- amd64 only.
- One host: no HA, a single point of failure.

## When to revisit

- **acksession picks a platform.** On Kubernetes: `/health` as liveness, `/ready` as readiness, `migrate_all` as a
  pre-upgrade job, the secret store; the images and `release.yml` stay.
- **An arm64 host**: a multi-platform build in `build`, and `ci` on each platform.
- **The registry moves**: `PULSE_REGISTRY` on the hosts, the image names in `release.yml`.
- **acksession requires signing or an admission policy**: sign the digests in `promote`.
- **Untagged candidates exceed about 20**: prune them in a scheduled job.
- **More than one host**.
