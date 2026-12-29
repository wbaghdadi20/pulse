# 43. Supply-chain checks: pinned, watched and scanned dependencies

- Status: accepted and built, 2026-12-10; amended 2026-12-26 (the label on Dependabot's
  PRs). Engineering choices, each with its options below; the GitHub settings that
  strengthen them are the owner's.
- Builds on: [ADR 0019](0019-image-stages-and-requirements.md) (image stages and
  requirements), [ADR 0020](0020-ci-and-releases.md) (CI and releases),
  [ADR 0029](0029-backups.md) (the backup image). Amends each of them.

## Context

A production-readiness review (2026-12-10) found that nothing told anyone when a
pinned Python package, a base image or a GitHub Action had a known
vulnerability, and nothing updated them. Actions ran by major tag (ADR 0020 said
so on purpose), so an action whose tag an attacker moved would run in CI and in
the release job, which has `packages: write`. Base images were floating tags, so
the image CI tested and the image the release built could start from different
bytes. The published image said nothing about what was in it or how it was
built. `DJANGO_SECRET_KEY` was the one secret without a rotation procedure.

Facts that shape the choices:
- The repository is private on the free plan: code scanning (SARIF upload) and
  enforced required checks need a paid plan, so results go to the job log.
- In March 2026 `aquasecurity/trivy-action` had 75+ tags force-pushed to an
  infostealer, and a Trivy release binary and its Docker Hub images were
  poisoned (GHSA-69fq-xp46-6x23). A commit pin protected the action's users; it
  did not protect users of the poisoned release.
- The official `postgres:16` image lags Debian's security fixes: on 2026-12-10
  its newest digest had 35 High vulnerabilities with a fix in Debian (openssl,
  libc).

## Options

### Update bot

| Option | Gives | Costs |
| --- | --- | --- |
| **Dependabot, `.github/dependabot.yml`** (chosen) | built into GitHub, no app or account; pip, docker, docker-compose and github-actions; updates commit pins with their version comment; `cooldown` | groups within one ecosystem only; a bad config shows only after merge (pre-commit `check-dependabot` checks it before); its PR body is not the template |
| Renovate (a GitHub App) | grouping across files and ecosystems, regex managers | an app with write access to install and trust; a second config language |
| By hand | nothing new | nobody does it: the review is the evidence |

### Package audit

| Option | Gives | Costs |
| --- | --- | --- |
| **pip-audit, pinned in requirements-dev.txt** (chosen) | no account or key; reads the pinned files without installing them (`--no-deps --disable-pip`); runs the same locally; Dependabot keeps it current | 18 more dev packages (its own dependencies); a PyPI or OSV outage fails the step |
| pip-audit installed in its own CI step | the dev requirements unchanged | the auditor's own dependencies unpinned |
| osv-scanner | many ecosystems | another binary to fetch and pin; its reusable workflow uploads SARIF (paid here) |
| Safety | a curated database | needs an account and an API key |

### Image scanner

| Option | Gives | Costs |
| --- | --- | --- |
| **Grype through `anchore/scan-action`, pinned by commit** (chosen) | no account or secret; `only-fixed` and `severity-cutoff: high` are exactly "a fixable High or Critical"; the same cataloguer (Syft) as BuildKit's SBOM, so the two list the same packages; Dependabot updates the action and the Grype it bundles | downloads Grype and its database each run (about a minute); ignore rules have no expiry of their own (a test adds one) |
| Trivy (`aquasecurity/trivy-action`) | also misconfigurations and secrets; `.trivyignore` has expiry dates | the March 2026 compromise above: a commit pin does not protect against a poisoned release we pin to |
| Grype as a digest-pinned container | no JavaScript action | Dependabot cannot update an image named in workflow YAML: the scanner goes stale |
| Docker Scout, Snyk | dashboards | accounts and tokens |
| GitHub code scanning | findings in the Security tab | paid on a private repository |

### Where the gates sit

| Option | Gives | Costs |
| --- | --- | --- |
| **Steps in the `ci` and `backup` jobs, plus a weekly run and a manual one** (chosen) | a PR that adds a vulnerable pin fails on itself; a release cannot publish past a finding (`publish` needs `ci`); new advisories against unchanged pins surface within a week | an advisory in a base image turns every open PR red until the fix merges; about 10 more billed minutes a week |
| A separate job or workflow | unrelated PRs not blocked | builds the image twice; by the merge rule ("`ci` green") a red scan would not stop a merge |
| At release only | PRs never blocked | found after it is merged and built on |
| Scheduled only | nothing blocked | nothing stops a vulnerable change |

### Base images

| Option | Gives | Costs |
| --- | --- | --- |
| **`name:tag@sha256:<multi-platform index digest>`** (chosen) | CI and the release start from the same bytes; Dependabot opens a PR per new digest, scanned before it lands; the tag stays readable | a base-image fix arrives only when that PR merges |
| Tags only | upstream fixes arrive on the next build | CI and the release can differ; Dependabot has nothing to update but the tag, which its ignore rules block |
| Digest only | shortest | nobody can read the version |

The backup image also runs `apt-get upgrade` at build time:

| Option | Gives | Costs |
| --- | --- | --- |
| **`apt-get upgrade --yes` in its `RUN`** (chosen) | Debian's security fixes at every build | not reproducible from the digest alone (it already was not: `apt-get install` is unpinned); may move the `postgresql-16` client to a newer minor, which pg_dump accepts (same major, ADR 0029) |
| No gate on the backup image | green today | the container that holds every dump and the database login keeps fixable openssl and libc vulnerabilities |
| One ignore entry per finding | green today | 35+ dated entries: noise |

The runtime image does not upgrade its packages: it is green on its digest, and
reproducibility is the point there.

### Actions

| Option | Gives | Costs |
| --- | --- | --- |
| **`owner/repo@<commit> # vX.Y.Z`** (chosen) | a moved tag changes nothing; Dependabot rewrites both | 40 characters a line |
| Major tags (ADR 0020 before) | the latest fixes of the major without a PR | whoever moves the tag runs code in the release job |

### Release attestations

| Option | Gives | Costs |
| --- | --- | --- |
| **`sbom: true` and `provenance: mode=max` on `docker/build-push-action`** (chosen) | an SPDX SBOM and SLSA provenance stored with the image in ghcr.io; no key or account | unsigned: they prove nothing against someone who can push to the package; ghcr.io lists an extra `unknown/unknown` entry per tag; BuildKit pulls its SBOM scanner image at build time |
| `actions/attest-build-provenance` (Sigstore-signed) | verifiable with `gh attestation verify` | signing is out of scope here; on a private repository it needs GitHub Enterprise Cloud |
| An SBOM file kept as a workflow artefact | readable without registry access | apart from the image; expires with the run |

### DJANGO_SECRET_KEY

It keys only the HMAC of the per-email wrong-password count
([ADR 0016](0016-rate-limiting.md)). No session, message, admin, password-reset
token or `django.core.signing` is in use; access tokens use `PULSE_JWT_SECRET`,
refresh and invite tokens are hashes. Rotating it logs no one out and restarts
the counts, which live a minute. `SECRET_KEY_FALLBACKS` is not needed until
something signs with the key; a test fails the day something does.

## Decision

- Dependabot watches every directory with a requirements file, a Dockerfile or a
  compose file with a third-party image, and the workflows: weekly, the
  Dockerfiles daily. Updates are grouped (minor and patch for packages and
  actions; one PR per image across directories), labelled `dependencies`, and every
  ecosystem waits 7 days (`cooldown`) before offering a release, base-image
  digests included, unless it is a security update. Python minors and majors,
  and Postgres and Redis majors, are ignored: those are deliberate moves. `ruff`
  is ignored: its pin must equal the pre-commit hook's rev.
- CI runs `pip-audit --strict --no-deps --disable-pip` on `requirements.txt` and
  `requirements-dev.txt`, both named (with `--disable-pip` the nested `-r` is not
  followed). Any known vulnerability fails.
- CI scans `pulse:ci` and `backup:ci` with Grype: a High or Critical with a fix
  fails. Exceptions are in `.grype.yaml`, each under `# until YYYY-MM-DD:
  <reason>`, at most 30 days ahead; a test fails on a missing date, a past one, or
  one more than 30 days ahead. The same for a `--ignore-vuln` in the audit step.
  Tests also fail on a `continue-on-error` or an `if:` on the audit or a scan step,
  and on a `||` in the audit's command: a gate cannot be switched off quietly.
- `ci.yml` also runs every Monday at 05:23 UTC and on demand.
- Every action is pinned by commit, every base image by digest; tests fail
  otherwise.
- Released images carry an SBOM and max provenance.
- SECURITY.md, _Secrets_, says what each key in `.env` protects and how to rotate
  `DJANGO_SECRET_KEY`.

## Consequences

- A new advisory in a base image turns every open PR red until the fix merges.
  Dependabot offers a new digest once it is 7 days old (the cooldown also applies
  to images: a hijacked tag is usually fixed by then), so a fix wanted sooner is a
  digest bumped by hand. The ways back to green are in DEBUGGING.md, _When a
  supply-chain check fails_, in order: merge the digest PR, bump the digest by
  hand, rebuild (the backup image), then a dated exception.
- Grype counts a fix in a later Python minor as "fixed": a High in CPython fixed
  only in 3.15 or 3.16 fails the gate with no 3.14 fix. The answer is a dated
  exception with that reason.
- Dependabot PRs follow its own body, not the template. They are merged like any other
  PR.
- The tests in `tests/test_supply_chain.py` hold the pins, the coverage of
  Dependabot and the dated exceptions, so they keep holding if the repository
  moves or is forked.

## Known limits

- The attestations are not signed.
- Only fixable High and Critical fail; a High with no fix passes, and so does
  everything Medium and below.
- Not scanned: the catcher, flaky and shop images (local targets), and the
  upstream Postgres and Redis images compose runs (we do not build them; on
  2026-12-10 `postgres:16` had 35 fixable High). Production Postgres and Redis
  are decided with the deployment artefact.

  > Replaced on 2026-12-14 by [ADR 0053](0053-deployment-artefact.md): the upstream images
  > production runs are scanned every week.
- CI's service containers and the pre-commit hooks are pinned by tag.
- Pinning `anchore/scan-action` does not pin the scanner: at run time it downloads
  Grype's install script and the v0.122.1 release from GitHub by tag, checked
  against that release's own checksums file. A tampered release could pass an
  image falsely. The step runs with `contents: read` and no secret, and never in
  the job that publishes. The local command in DEBUGGING.md pins the Grype image
  by digest.
- Dependabot alerts, security updates and GitHub's own refusal of unpinned
  actions are repository settings, on as of 2026-12-26; no file here holds them.
- acksession has not said whether its platform requires a scanner, signed images,
  an admission policy or its own registry. This works on compose on one host with
  no account or secret. If they answer: signing (keyless cosign or their keys)
  with the registry move, their scanner next to or instead of Grype, and the
  attestation format their admission policy reads.

## When to revisit

- A `.grype.yaml` entry renewed twice: the image needs another base, or the
  runtime image needs `apt-get upgrade` too.
- The image scan red on main more than 3 days in a month, or a base-image fix
  bumped by hand inside the cooldown more than once a month: drop the cooldown on
  the docker entry.
- More than about 8 Dependabot PRs a week: widen the groups or the schedule.
- acksession names a scanner, signing or an admission policy.
- The repository goes public or to a paid plan: SARIF to code scanning, required
  checks, signed GitHub attestations.
- The registry moves.
- Python 3.15 is adopted: the python ignore rule and every digest move with it.
- Something starts signing with `DJANGO_SECRET_KEY` (sessions, the admin,
  password-reset tokens, `django.core.signing`): `SECRET_KEY_FALLBACKS` and new
  rotation steps; `tests/accounts/test_secret_key_rotation.py` fails first.

## Amended 2026-12-14: the backup image is published ([ADR 0053](0053-deployment-artefact.md))

The release publishes `pulse-backup` beside `pulse`, with the same SBOM and provenance, from the bytes CI's
`backup` job scanned. A release host no longer builds `backup/` and its `apt-get upgrade` at deploy time.
Scanning what production runs is ADR 0053's D8: every week, `ci.yml`'s `released-images` runs the same Grype gate on
the newest release's `pulse` and `pulse-backup` and on the postgres, redis and caddy digests in `compose.yaml`, off
the merge and release paths. The two known limits above on upstream images and on released images ageing now have
that weekly signal; the fixes stay a digest pull request or a PATCH release. The caddy image is pinned by digest like
the others, and Dependabot's `docker-compose` entry watches it.

> Since 2026-12-28 no proxy is shipped ([ADR 0053](0053-deployment-artefact.md), D6 as amended): the caddy image is gone.

## Amended 2026-12-17: a Debian fix before its digest, and restic built from source

On 2026-12-16 at about 21:50 UTC Grype's database gained two sets of Highs, and every pull request's `ci` and
`backup` jobs failed on them:
- the runtime image: CVE-2026-150246 in Debian's shadow (`login.defs` and `passwd` 1:4.17.4-2), fixed in
  1:4.17.5-0+deb13u1 in trixie-security. The newest `python:3.14-slim` digest, built 2026-12-08, still has
  1:4.17.4-2. (The backup image's `apt-get upgrade` already installs the fix.)
- the backup image: restic 0.20.0's release binary, built with go1.27.4 and `golang.org/x/net` v0.62.0:
  GO-2026-7037, 7038, 7051 and 7052, fixed in Go 1.27.5 and x/net 0.64.0. 0.20.0 is restic's newest release, and its
  main branch still requires x/net 0.62.0.

A fixed release existed for each, so a dated exception was not the answer (DEBUGGING.md keeps those for "no fix
for the version Pulse uses").

### The runtime image: a Debian fix no digest carries yet

| Option | Gives | Costs |
| --- | --- | --- |
| **`apt-get install --only-upgrade <package>=<fixed version>` in the `base` stage, removed once a digest has those versions** (chosen) | green the day Debian ships the fix; the exact versions written down, so every build of a commit installs the same bytes; `dev` and `runtime` both build on `base` | removed by hand. Debian's security archive keeps only the newest version, so a later fix to the same package breaks the build until the line goes or moves: loud, not a silent drift. Once a digest has a newer version, apt refuses the downgrade and the digest PR fails until the line goes |
| `apt-get upgrade --yes`, as the backup image | every Debian fix at each build | the runtime image changes from build to build: the reproducibility this ADR keeps it for |
| A dated `.grype.yaml` exception until the digest arrives | nothing in the image | ships a known High that has a fix |
| Wait for a digest | nothing | every pull request red for an unknown time: the image's last rebuild was 8 days earlier, and Dependabot's cooldown adds 7 |

### restic: a Go fix with no restic release

| Option | Gives | Costs |
| --- | --- | --- |
| **The release's signed source, built with restic's own `build.go` in a `golang:<version>-alpine@<digest>` stage, after `go get` of the fixed module** (chosen; ADR 0052 named it as the answer to a Go finding) | the fixed Go and x/net now; the same version, build tags (`selfupdate`, `disable_grpc_modules`), `-trimpath` and `CGO_ENABLED=0` as restic's release binaries; Dependabot watches the `golang` image, so the next Go fix is a digest PR; cross-compiled on the build platform for the target, about 35 s on a laptop | not restic's published bytes: our build, with module versions restic did not release. The modules come from proxy.golang.org at build time, checked by restic's `go.sum` and, for the new ones, Go's checksum database. A module bump is by hand, and `go get` moves a module down too: the line goes when a restic release requires that version |
| Debian's `restic` package | apt keeps it current | an older restic and Debian's Go: rejected in ADR 0052 |
| A dated exception until restic releases | restic's own bytes | known Highs with a fix, in the image that holds every dump and the repository password |
| Wait for a restic release | nothing | no date; every pull request red meanwhile |

### Decision

- The runtime image takes a Debian fix before its digest does with an exact-version `--only-upgrade` in `base`,
  under a comment naming the advisory; it goes in the pull request that moves the digest to one with those versions.
  The first one, for CVE-2026-150246, went on 2026-12-25 with the digest that has 1:4.17.5-0+deb13u1.
- The backup image builds restic from its release's source tarball (`ADD --checksum` with the sha256 of the release's
  signed `SHA256SUMS`) in a digest-pinned `golang` stage. A Go fix is a bump of that image; a module fix is a
  `go get <module>@<fixed>` before `go run build.go`.
- `tests/test_supply_chain.py` reads a `FROM --platform=<...>` line, so the `golang` stage's digest is held like the
  others.

### When to revisit

- A second Debian fix taken this way within a month: `apt-get upgrade` in the runtime image too, with this ADR's
  reproducibility trade-off decided again.
- restic publishes its binaries with a Go and modules free of fixable Highs, and Go findings in it stay rare: its
  release binary again (the build stage costs about 35 s a build and a module line to keep).

## Amended 2026-12-18: the weekly scan of what production runs has its own workflow

`ci.yml`'s `released-images` jobs moved to `.github/workflows/image-scan.yml` ([ADR 0053](0053-deployment-artefact.md),
amendment 2026-12-18). The Grype gate is the same (`.grype.yaml`, fixed only, High and above); a scan that could not
finish is now red and reported as such, never clean, and a red scheduled run opens or comments on an `image-scan`
issue instead of e-mailing whoever last changed the `cron` line. The gates in `ci` and `backup` are unchanged.
