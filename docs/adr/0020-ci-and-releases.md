# 20. Every pull request passes CI; a version tag publishes the image

- Status: accepted, amended 2026-11-25 (API documentation, then the release check),
  2026-12-07 (no check is enforced by GitHub), 2026-12-10 (the release after a bad
  one takes the number it needs) and 2026-12-26 (no check on a pull request's description)
- Date: 2026-11-12 (D9)

## Context

Until D9 the checks (ruff, mypy, pytest) ran when the author remembered, on the
author's machine, and "the version of Pulse" meant whatever `main` was that day.

## Options for the pipeline's shape

1. **One job per check, in parallel.** Fastest. Each job installs the
   dependencies again, and tests run even when the linter has already failed.
2. **One job, steps in order** (chosen): ruff, mypy, migrations check, pytest,
   docker build, run the image. The cheap checks fail first.

## Options for where the tests run

1. **Inside Compose on the runner**, as in development. One way of running; a
   slower start and a second layer to debug.
2. **On the runner, with Postgres and Redis as service containers** (chosen, and
   the ticket's). They are on `localhost` there, not under their Compose names,
   which works only because every host comes from an environment variable.

## Options for what a release is

1. **Every push to `main` publishes `latest`.** No one can say which version is
   running or go back to the one before.
2. **A semantic version tag publishes that version** (chosen): `v0.1.0` becomes
   `ghcr.io/<owner>/pulse:v0.1.0` and `:latest`.
3. **Publish from CI on `main`, and have the tag only re-label that image.** The
   image that was tested is the image that ships, byte for byte. Needs a push on
   every commit and a second registry step. The right next move.

## Decision

- `ci.yml` runs on every pull request and every push to `main`, with
  `HYPOTHESIS_PROFILE=ci`: 2000 examples per property, no deadline per example
  (a shared runner can stall one), and the failing example printed (CI keeps no
  example database).
- Its last step runs the image it built, not only builds it (ADR 0019).
- The check `ci` is required on `main`, for administrators too. (Never in force:
  amendment of 2026-12-07.)
- `release.yml` runs on tags matching `v*.*.*`. It calls `ci.yml` on the tagged
  commit, then builds and pushes. It logs in with the workflow's own
  `GITHUB_TOKEN`; only that job has `packages: write`.
- A pre-release tag (`v0.2.0-rc.1`) is published under its own name and does not
  move `latest`.
- `compose.release.yaml` runs api, worker and beat from a published version.

## Consequences

- A release is rebuilt from the tagged commit, not promoted from the CI build
  (option 3). The base image or a wheel could differ between the two builds.
- Nothing stops a tag on a commit that is not on `main`. CI still has to pass on it.
- A tag is never moved: a published version would change under whoever runs it.
  A bad release is followed by the next release, numbered by the README's _Which
  number_ (amended 2026-12-10; this line first said "the next patch version").
- Rolling back means running the previous tag. It does not undo migrations the
  newer version applied.
- The actions are pinned to major versions (`actions/checkout@v7`), as GitHub's
  guides show. Pinning to commit hashes would protect against a moved tag, at the
  cost of updates by hand or by Dependabot.
- The mutation tests are not in CI: minutes per run, and a score to read, not a
  pass or fail.
- A new package on ghcr.io is private until its visibility is changed by hand.

## Amended 2026-11-25 (API documentation)

- A step "API schema is current" runs after "Migrations match the models": it
  generates the OpenAPI schema with `--validate --fail-on-warn` into a temporary
  file and `diff -u`s it with `docs/openapi.yaml`. It fails on a schema warning
  (a plain `APIView` without its documentation), an invalid schema, or a committed file that
  is not what the code generates. The fix is `make openapi` and a commit (ADR 0028).
- "Image works" also fetches `/schema`, `/docs` and Swagger UI's main script under
  `/static/` from the runtime image: the files `collectstatic` put there, served by
  WhiteNoise. And it checks that Swagger UI's `oauth2-redirect.html` is not there
  (404).

## Amended 2026-11-25 (the release checks the API version)

`SPECTACULAR_SETTINGS["VERSION"]` is typed by hand and becomes `info.version` in
`docs/openapi.yaml` and on `/docs`. Releases are tags. Nothing linked the two: a
`v0.3.0` image could show "0.2.0" on its docs, and its users would think it old.

| Option | Gives | Costs |
| --- | --- | --- |
| **Typed by hand, and the release fails on a tag that is not `v` + `info.version`** | a forgotten bump cannot ship; the committed file stays what the image serves | one more step per release (set it, `make openapi`, merge, then tag); a forgotten one fails the release, which is redone |
| Taken from the tag at build time (a build argument read into settings) | never typed | the committed file can only hold a placeholder (`dev`), so CI's diff and the "`/schema` is the committed file" test need an exception; local docs show `dev` |
| A separate API version, bumped only when the API changes | the OpenAPI meaning of `info.version` (the document's version) | a second number to explain, and still typed by hand |

- `release.yml` has a job `version` that runs `.github/release_version.py` with the
  tag. It reads `docs/openapi.yaml` as YAML (no text search) and fails unless the
  tag is `v` + `info.version`, exactly: a pre-release tag needs the same suffix in
  the setting. `publish` needs `ci` and `version`, so nothing is pushed when it fails.
- It compares with the committed file, not with the setting: CI on the same commit
  already fails when the file is not what the settings generate.
- `tests/test_release_version.py` checks the script: equal passes, any difference
  fails naming both, and the committed file passes for its own version.

When to revisit: releases cut often enough that the bump commit is a chore (more
than about one a week), or images wanted for commits that are not releases (nightly
or per-branch builds), whose docs would need a version of their own. Then build the
version from the tag.

## Amended 2026-12-07 (no check is enforced by GitHub)

The Decision says the check `ci` is required on `main`. It never was: `main` has no
branch protection and no ruleset. GitHub offers neither for a private repository on
the free plan; the API answers 403 "Upgrade to GitHub Pro or make this repository
public" to both. Nothing stops a merge of a pull request whose `ci` is red.

| Option | Gives | Costs |
| --- | --- | --- |
| **A rule, not a setting: a pull request is merged only when `ci` is green on its head (AGENTS.md, _Git and pull requests_)** (what holds today) | nothing to pay; the person who merges sees the checks next to the button | a merge on a red or unfinished `ci` is possible, by mistake or by a second person who does not know the rule |
| GitHub Pro (or Team), then branch protection with `ci` required, for administrators too | the Decision as written: a red pull request cannot be merged | a paid plan per person |
| Make the repository public | branch protection for free | the code, its history and its issues are public |

docs/DEVELOPMENT.md (_Continuous integration_) says what holds.

The repository is now public, and since 2026-12-25 a ruleset holds the third option: `main` takes only pull requests
with `ci`, `compat`, `compose`, `backup` and `catcher` green.

Amended 2026-12-26: the check that a pull request's description named its ticket is removed. It was never one of
those five, and without it the repository depends on no ticket tracker.

When to revisit: a second person who can merge, the repository made public or moved
to a paid plan (then require `ci` on `main`), or a merge found on a red
`ci`.

## Amended 2026-12-07 (repository rules as checks)

Rules that only a reviewer caught become checks that fail CI.

- **ruff lints as Python 3.14** (`target-version = "py314"`), the version of the
  app image and CI; with no target it assumed 3.11. That turns on UP037 (quoted
  annotations, deferred on 3.14) and UP046/UP047 (PEP 695 generics), and the
  formatter writes `except A, B:` (PEP 758) where there is no `as`.
  `backup/**` stays at `py313` (`per-file-target-version`): the backup image is
  `postgres:16` with Debian's Python 3.13, where `except A, B:` is a syntax error.
  Rejected: py313 everywhere (loses UP037), and `# fmt: skip` on each `except`
  (pre-commit's formatter would fight every new one).
- **Banned APIs** (ruff TID251): `uuid.uuid7` (an id a client sees would carry its
  creation time), and every django-tenants and tenant-schemas-celery schema switch
  ruff can resolve, outside `orgs/tenancy.py`. ruff resolves names through imports
  only, so it cannot see a switch on a subscript (`connections["default"]`), a
  `cast(...)` or an organization instance (`org.activate()`). "Tenant boundaries
  (script)" runs `check-tenant-boundaries.py`, which matches by name at any call
  outside `orgs/tenancy.py` and `orgs/middleware.py`, tests and migrations
  included: `schema_context`, `tenant_context`, `set_schema`,
  `set_schema_to_public`, `set_tenant`, and `.activate()` or `.deactivate()` with
  no arguments on anything not imported from `django.utils` (whose `timezone` and
  `translation` have their own). Neither tool sees a switch reached through
  `getattr(...)` or a bound method kept in a variable and called later, or a
  switch made in SQL in a migration (`migrations.RunSQL` with `SET search_path`,
  or `set_config('search_path', ...)`): those stay review. One exemption marker
  serves both: `# noqa: TID251`, on the import for ruff and on one of the call's
  lines for the script; `grep -rn "noqa: TID251"` lists every exemption.
- **Migration rules** run `check-migrations.py --all` over every migration of the
  root apps. Whole tree, not the files a pull request changed: the same command
  gives the same answer on a pull request, a push to `main` and a release's
  `workflow_call`, with no history to fetch and no base to compute.
- Two migrations released in v0.1.0 break rules written after them (a plain
  `AddIndex` on `checks`; `django.contrib.postgres` operations instead of
  `core.migration_operations`). An applied migration is never edited, so the
  script lists those (file, problem) pairs in `RELEASED_BEFORE_THE_RULE` and prints
  them as `known`. A new kind of problem in the same files still fails.
- `tests/test_project_files.py` keeps `[tool.mypy] files` and `known-first-party`
  complete: mypy skips a missing package's modules that nothing imports.

When to revisit:
- the backup image moves to Python 3.14: drop the per-file target;
- ruff resolves banned calls through types: drop the script's switch check;
- a third released migration would need the list: check a rule's migrations at
  the release that adds the rule instead;
- either script takes more than a few seconds in CI.

## Amended 2026-12-10 (supply-chain checks)

[ADR 0043](0043-supply-chain-checks.md) replaces two of the consequences above:

- The actions are pinned to commits (`actions/checkout@<40 hex> # v7.0.1`), kept
  current by Dependabot; `tests/test_supply_chain.py` fails on any other form. A
  moved tag no longer runs in the job with `packages: write`.
- With base images pinned by digest and every package pinned, the release's
  rebuild starts from what CI scanned; it can still differ in timestamps and in
  the backup image's Debian packages. Promoting the tested image (option 3)
  stays the next move.

And adds:

- `ci` audits the pinned packages (pip-audit) after installing them, and scans
  `pulse:ci` and `backup:ci` with Grype as each job's last check. A finding fails
  the release too, since `publish` needs `ci`.
- `ci.yml` also runs every Monday at 05:23 UTC on `main` (`schedule`) and on
  demand (`workflow_dispatch`): new advisories arrive against pins that did not
  change.
- The release attaches an SPDX SBOM and max-mode SLSA provenance to the image.

## Amended 2026-12-10: the `compat` job ([ADR 0041](0041-releases-that-stay-compatible.md))

`ci.yml` gains a job, `compat`, beside `ci`, `compose`, `catcher` and `backup`: it
compares the commit with the last release at or above v0.2.0 (oasdiff on the API
schema, `check-migrations.py --since` on new migrations, and a release drill that
runs the last release's image on the commit's schema and rolls back to it). It
needs `packages: read` to pull that image, so the release workflow's `ci` job,
which calls `ci.yml`, grants it too; only `publish` writes. A release whose API
breaks without the version allowing it, or whose migrations the previous release
cannot run on, is not published, since `publish` needs `ci`.

"Rolling back means running the previous tag", under Consequences, now holds
without hand-run steps: every release's migrations work with the release before
it, and the previous tag's `migrate_all` applies nothing (ADR 0041). Only a
planned stop has its own way back. Releases are still cut from `main` only: a
patch built off an older tag with a migration of its own would split the history
the drill compares.

The merge rule of the 2026-12-07 amendment's chosen option now names both jobs: a
pull request, Dependabot's included, is merged only when `ci` and `compat` are
green on its head (AGENTS.md, _Git and pull requests_). Still a rule, not a branch
protection setting, for the same reasons.

## Amended 2026-12-14: promotion ([ADR 0053](0053-deployment-artefact.md))

A release is promoted, no longer rebuilt (option 3). `release.yml` runs `version`, then `build`, which pushes
`pulse` and `pulse-backup` by digest with no tag, then `ci` (`ci.yml` given those digests as the inputs `image` and
`backup_image`, which its jobs pull instead of building), then `promote`, which tags the same digests. `publish` is
gone: only `build` and `promote` write packages, and nothing is tagged unless `ci` passed on those bytes. The
consequence "A release is rebuilt from the tagged commit" no longer holds.

## Amended 2026-12-15 (package visibility)

"A new package on ghcr.io is private until its visibility is changed by hand" did not hold here: `pulse-backup`,
created by `release.yml` in this public repository on 2026-12-15, was public from the start, and `pulse` was public
by then too. Both are public; whether they stay so is the owner's decision ([ADR 0053](0053-deployment-artefact.md)).

## Amended 2026-12-26 (the image is checked in `compose`)

`ci` was the longest job (667 s, median of 32 runs), so a pull request waited for it. 122 s of it checked the pulse
image after the tests, on an image `compose` builds too.

| Option | Gives | Costs |
| --- | --- | --- |
| **The image's checks in `compose`, on the image its stack just ran (chosen)** | one build less per run; `ci` ends sooner; still five jobs | `compose` is longer; a red `compose` may be the image, not the stack: the step's name says which |
| A job of its own | the shortest `ci` and `compose` | a sixth job per run, of the 20 GitHub runs at once for this account; a new required check, or one that blocks nothing |
| Leave them after the tests | no change | every run waits for them last |

The same steps run, on the same Postgres and Redis images. GitHub requires `ci` and `compose` alike, and a release
needs both.

When to revisit: `compose` becomes the longest job.

## Amended 2026-12-26 (the tests in two parts, `ci` as their gate)

After the change above the tests were still the longest wait: 467 s (median of 27 runs) on the four cores of one
runner, all busy. `ci` split into `checks` (secrets, audit, lint, types, schema), `tests` twice, and `ci`, which passes
only when they all did.

| Option | Gives | Costs |
| --- | --- | --- |
| **Two parts and a gate named `ci` (chosen)** | the required name stays; a lint or type error shows in about 90 s | three jobs more per run, of the 20 GitHub runs at once for this account |
| Three parts or more | shorter still | each part repeats about 45 s of setup, and `compose` and `backup` are longer than a third part would be |
| The parts as required checks of their own | no gate job | each change of their number needs an administrator, and a part not listed blocks nothing |
| A larger runner | no split | paid |

- A test's part comes from a hash of its name, not from a stored list or timings: a new test always has one, and
  `tests/test_ci_workflow.py` proves that the parts hold each test once.
- `ci` runs always: GitHub counts a skipped required check as passed.

When to revisit: the parts are again the longest job, or runs often wait for a runner.
