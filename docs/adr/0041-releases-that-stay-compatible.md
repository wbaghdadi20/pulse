# 41. Releases that stay compatible: the database one release back, the API with notice

- Status: accepted and built, 2026-12-10. One policy in two parts with windows of
  their own: (A) the database, where every migration works with the previous
  release; (B) the public API, where a change follows a deprecation policy. The
  owner decided the windows (one release back for the database; at least 90 days
  and one release of notice for the API, removal decided from measured use), the
  version line (below 1.0 until Pulse is released or handed over), the planned stop
  as the announced fallback, and the template's window; the rest are engineering
  choices, each with its options below. Since 2026-12-28 the notice is promised from
  1.0.0 on ([amendment](#amended-2026-12-28-the-notice-starts-with-100)).
- Amends: [ADR 0026](0026-schema-per-tenant.md) (rule 3: a template up to one
  release ahead of the code is cloned), [ADR 0020](0020-ci-and-releases.md) (the
  `compat` job), [ADR 0028](0028-api-documentation.md) (versioned URLs).

## Context

Clients are about to call Pulse with API keys, from scripts nobody at Pulse can
change. Two things broke them on every release:

- **The order of a release.** README "Running one" started the new code, then ran
  `migrate_all`. Until each organization's schema was migrated, its routes answered
  500 and its checks recorded nothing: a monitor that stops monitoring. A rollback
  was a list of hand-run `migrate_schemas` steps per version, some of which lost
  data. (`make up` already migrated first; the README and the Makefile disagreed.)
- **No promise about the API.** Paths carry no version, nothing said what may change
  between releases, and nothing could tell a client that an operation was going.

Migrating first raises one more problem: a clone of the template records the code's
migrations from disk, so old code refused a template that a newer release had
migrated (ADR 0026, rule 3). Every signup during a release would answer 503, and
every signup after a rollback, until the template was taken back by hand.

The only release, v0.1.0, has no organizations; `migrate_all` refuses its database.
The first release anything can be compatible with is v0.2.0, not tagged yet.

## A. The database

### Options: the order of a release

| Option | Gives | Costs |
|---|---|---|
| Code first, then `migrate_all` (as the README said) | No rule on migrations | 500s and lost checks in every organization until its schema is migrated; rollback by hand |
| A planned stop on every release | Any migration is allowed | Minutes without checks, API or status pages for every client, every release |
| **Migrate first, while the previous release serves; then roll the code (chosen)** | Nothing answers 500, no check is lost; a rollback is the previous image | Every migration must work with the previous release's code: removing or renaming takes two releases |

> Measured on 2026-12-28: "Nothing answers 500, no check is lost" holds for the migrations. While
> the containers are replaced, checks are lost and the API does not answer (note of that day, below).

### Options: how compatibility is proven

| Option | Gives | Costs |
|---|---|---|
| The previous tag's whole test suite against the new schema | The most code paths | pytest-django builds its own database from the old code's migrations; the migration tests roll schemas back; the schema tests compare exact names. Mostly false failures, and a venv per tag |
| **A release drill with the real images (chosen)** | The production order itself: the previous image seeds and serves, the new `migrate_all` runs under it, the old code answers again, the new code replaces it and writes, the previous image comes back, its `migrate_all` applies nothing, and it reads what the new code wrote (a monitor, an organization with its monitor) | Covers what its smoke calls (signup, login, teams, monitors, check now, uptime, status page, a scheduled check); 2 to 4 minutes in a parallel job |
| **A static rule on new migrations (chosen, with the drill)** | Fails an unmarked drop, rename, `uq_` constraint removal or `NOT NULL` column without a database default, before anything runs, and points at the rule | Judges operations, not what the old code reads: the drill decides |

The smoke uses only the operations of the floor release (v0.2.0). That release has
no smoke of its own, so the commit's smoke, kept to those operations, stands in for
"the previous release's smoke"; it grows when the floor moves.

### Options: the template's window

| Option | Gives | Costs |
|---|---|---|
| Keep ADR 0026 rule 3 (exactly the code's migrations) | No change | Signups answer 503 through every release and after every rollback |
| Accept any template not behind the code | Simple | A template two releases ahead, or half migrated by a run that died, is cloned: the clone holds tables the code may not run on, or misses some |
| Compare the template's applied migrations with each release's list | Exact | Every release would ship the migration lists of the one before it: a manifest per release, which this ADR leaves out |
| **Only migrations this code was proven to run on, and never half migrated (chosen)** | Signups work during a release and after a one-release rollback; a run that died, a template two releases ahead, or one left two releases ahead by two rollbacks refuses signups (503, logged) until `migrate_all` finishes | A small public table, `schema_releases`, written by `migrate_all` |

`schema_releases` holds, per schema (public, the template, every organization):
- `release`, the `info.version` of the code whose `migrate_all` last finished it, a
  rollback's included (what `make releases` shows);
- `newest_release`, the newest release that finished a run on it: a high-water
  mark, which a rollback leaves, since its migrations stay;
- `base_release`, the release that had run last when `newest_release` first ran:
  CI proved `newest_release`'s migrations against it (the compat job's baseline,
  which skips withdrawn releases, below), since releases are installed in turn
  (Decision 10);
- `state`, `migrating` (written and committed before the schema is migrated) or
  `ready` (written only after it fully succeeded). A run that dies leaves
  `migrating`.

Code at release V clones the template only when it is `ready` and V is its
`newest_release` or its `base_release`. So after 0.3.0 and a rollback to 0.2.0,
0.2.0 clones (base 0.2.0); after 0.4.0 and two rollbacks, to 0.3.0 then 0.2.0, the
template holds 0.4.0's migrations, proven against 0.3.0 only, and 0.2.0 refuses. A
clone's row copies the template's. Versions compare as `packaging` does. A run
holds one advisory lock (`MIGRATE_ALL_LOCK`, on a connection of its own, since
`migrate_schemas` closes the command's after each schema) from the template to its
last mark: a second run at the same time stops there and says so, so it can never
mark `ready` the template or an organization the other is migrating. The lock is
taken after `public`, whose `orgs.0006` refuses while any other client is
connected, the lock's own connection included; `public`'s row is not what a clone
reads. Before each `ready` and at its end, the run checks on that connection that
it still holds the lock; if the session was ended (by hand, README), another run
may have started, so it stops and marks nothing more.
`django_migrations` stays each schema's record of what is applied; the table is
only the window.

### Options: the signal for a migration that cannot be split

| Option | Gives | Costs |
|---|---|---|
| **A registry, `PLANNED_STOPS` in `migrate_all.py`, beside `PREFLIGHT_CHECKS` (chosen)** | One place to look, as for the preflight; the preflight names it; `migrate_all` refuses while another client is connected | A line to add, kept by review and by a test that each entry names a migration of the code |
| An attribute on the Migration class | Local to the migration | Nothing else in Pulse reads migration attributes; `migrate_all` would have to load every migration |
| Release notes only | Nothing to build | Nothing enforces it: an operator who skips the notes runs it under live traffic |

### Decision

A release migrates first and rolls the code after: `make preflight`, then `make up`
(`migrate_all` in a one-off container of the new image while the previous one
serves, then `up -d --wait`). The supported rollback window is one release (N-1):
the previous release's image runs on the newer schema. From v0.2.0 on:

1. **Expand, then contract.** A release's migrations work with the previous
   release's code: they add tables, nullable columns, columns with a constant
   `db_default` (Django drops a plain `default=` from the database, so the old
   code's INSERT would fail), indexes (concurrently on `checks` and `check_hours`),
   and constraints the previous release's validation already enforces.
2. **Destructive steps only in the contract phase.** A drop, a rename, or `NOT NULL`
   on existing data ships at least one release after the code stopped using the
   column. Release N stops reading it and drops it from the model state only
   (`SeparateDatabaseAndState`, its `state_operations`, after making it nullable or
   giving it a `db_default` if it is `NOT NULL`); release N+1 or later drops it,
   marked `# contract:`. A rename is add, copy, then drop the old one.
3. **No table rewrite while the old code serves.** A volatile default, a type change
   or a repair under `LOCK TABLE` on a large table is a planned stop, or a batched
   backfill over releases (ADR 0003, amended 2026-11-24).
4. **The planned stop, the announced fallback.** A migration that cannot be split is
   registered in `migrate_all.PLANNED_STOPS` with its reason. The preflight fails,
   naming it; `migrate_all` refuses while another client is connected, then prints
   `Planned stop: <migration>: <reason>` and migrates. Clients are told first.
5. **Marking.** Each contracting operation in a new migration carries
   `# contract: <why the previous release no longer needs it>` on its line or the
   line above; `check-migrations.py` fails one without it.
6. **Celery messages.** During the roll, the new worker runs tasks the old beat
   queued, and after a rollback the reverse: a task's name and arguments stay
   accepted for one release (new arguments optional, a removed task kept as a stub
   for a release). Review only.
7. **Releases come from `main` only** (ADR 0020).
   > Qualified on 2026-12-29: still true. The one exception planned, and what must
   > be built first: docs/DEVELOPMENT.md, _Fixing a released version_.
8. **A rollback is the previous image.** Its `migrate_all` applies nothing, and
   records the previous release as the one that ran. The rolled-back release is
   then withdrawn: added to `.github/withdrawn_releases.txt`, so the next release
   is proven against the one production runs (below).
9. **Failures are visible and repairable.** `migrate_all` logs one structured ERROR
   (`schema not migrated`, naming the schema, or an organization by its slug and
   public id) for the schema that failed, exits non-zero, and leaves that schema
   `migrating`. Run again, it applies what is left and finishes every schema
   (`tests/orgs/test_schema_releases.py`). `make releases`
   (`manage.py schema_releases`) lists every schema's release, its newest release
   when that is another, and its state; it changes nothing, and exits non-zero
   naming each schema not ready at the release that runs. `/ready` keeps its
   meaning (Postgres and Redis answer); metrics and paging on a failed migration
   are a separate piece of work, not built here.
10. **Releases are installed in turn**, planned stops included. CI proves each
    release against the one before it only, so N to N+2 would run N+2's migrations
    under N untested, and record N as the release N+2 was proven against, which
    would let N clone a template holding N+1's and N+2's migrations after a
    rollback. Each release names the one it was proven against
    (`orgs.releases.PREVIOUS_RELEASE`, set with the version bump; the compat job
    fails a bump that names another than its baseline). `migrate_all`, the
    preflight included, refuses before changing anything when a schema's newest
    release (public, the template, an organization) is older than that one, and
    names it: the oldest `newest_release` among them, since a
    run that stopped partway leaves the schemas after it at the release before. A withdrawn
    release in between does not count: the next one is proven against the release
    that runs.

### Options: a release that skips one

| Option | Gives | Costs |
|---|---|---|
| A line in "Running one" | Nothing to build | Nothing enforces it; a skip is silent |
| Prove each release against every older one | Any order works | A drill per older release, growing with every release |
| **Each release names the one it was proven against; `migrate_all` refuses an older database (chosen)** | The skip is refused before anything changes, with the release to install first; CI keeps the name true | One constant to set with each version bump |

**Proof.** CI's `compat` job compares every commit with the newest `vX.Y.Z` tag it
contains, other than its own, at or above v0.2.0 and not withdrawn:
`check-migrations.py --since <tag>` on new migrations, and the release drill
(`.github/compat_drill.sh` with `.github/compat_smoke.py`). With a planned stop
due, the drill stops the previous release before migrating and warns. Until v0.2.0
is tagged the job says there is nothing to compare, and passes.

### Options: the baseline after a rollback

After N+1 is rolled back to N, its fix ships as N+2. Compared with the newest tag,
N+1, CI would prove N+2 against a release production does not run, and a contract
step in N+2 whose expand only N+1 shipped would break N during `make up`.

| Option | Gives | Costs |
|---|---|---|
| The newest tag, always | Nothing to keep | The case above passes CI |
| "Rolling back" forbids contract steps in the next release | Nothing to build | A rule nothing checks |
| An override naming the release that runs, set by hand in CI | Exact | Forgotten as easily as the rule |
| **A committed list of withdrawn releases (chosen)** | The rollback runbook adds the tag in a pull request; `compat_baseline.py` skips it, so every later commit is compared with N; reviewed and kept in git | One file, one runbook step |

**A baseline of your choice.** The job takes a tag or a commit as its baseline
(`workflow_dispatch`, input `baseline`); a commit
has no image, so it is built from source. That is how the baseline path was run on
this ADR's own pull request, against `main` before it (README, Continuous
integration). Pulling a release's image from ghcr.io is the one step no run has
proved yet: the first pull request after v0.2.0 is tagged does (Known limits).

## B. The public API

### Options: versioning

| Option | Gives | Costs |
|---|---|---|
| A path prefix (`/v1/`) | A break can run beside the old shape | Two of every route, test and schema from the first break on; every client URL changes once now |
| A header or media-type version | Same, without new URLs | The same doubling, and harder to see in logs and docs |
| **No version in the request; additive changes, deprecation before removal (chosen)** | One API, one schema; clients change only when something they use is removed, with notice | A client that cannot move before a sunset is not served |

### Options: the breaking-change check

| Option | Gives | Costs |
|---|---|---|
| **oasdiff (chosen), with a small check of our own on removals** | oasdiff reads OpenAPI 3.0, knows `deprecated` and `x-sunset`, and is one static binary, pinned and checked by SHA-256. It lets a deprecated operation without a sunset be removed, so `.github/compat_removals.py` fails any operation removed without a past `x-sunset` | Both see only the schema: the meaning of statuses, the order of answers and the webhook payload stay with review |
| openapi-diff | Similar rules | A JVM in CI |
| A script of our own for everything | Exactly Pulse's rules | Reimplements oasdiff's, and keeps them up to date |

### Options: the deprecation signal

| Option | Gives | Costs |
|---|---|---|
| **`Deprecation` (RFC 9745) and a `Link` to the notice, `Sunset` (RFC 8594) once removal is decided, and `deprecated` in the schema (chosen)** | Standard; a script or a gateway can watch for them; `/docs` shows it | Headers name an operation, not a field: a deprecated field is marked in the schema and the release notes only |
| A field in every body | Visible in any client | Changes every answer's shape |
| Docs only | Nothing to build | Scripts never read docs |

### Decision

1. **The serializers are the contract.** An API field's name is its serializer
   field's, never its column's: a database rename keeps the API name with `source=`.
   oasdiff fails a renamed field like any other removal.
2. **Additive within a version line.** New endpoints, new optional request fields,
   new response fields, new error answers for new input; clients ignore fields they
   do not know. Breaking: removing or renaming an endpoint, field or enum value; a
   new required request field; a narrower range; a changed type, status, error
   shape, authentication or order of answers; a change to an alert webhook's
   payload, headers or signature that breaks a receiver.
3. **Deprecation is a minimum, not a date.** At least 90 days and one release
   between the release that deprecates and the one that removes; removal is
   decided from measured use, never automatic. One exception, decided
   2026-12-28: v0.3.0 replaces v0.2.0's webhook signature without notice, because every
   v0.2.0 receiver must take a new secret at that upgrade anyway, so sending the old
   signature beside the new one would keep none of them working
   ([ADR 0074](0074-standard-webhooks.md)). For webhooks the 90 days are a promise from
   1.0.0 on; before that, a change that breaks a receiver is marked and the upgrade notes
   say what to do. A deprecated operation is marked with
   `core.deprecation.deprecated(since=..., link=...)`: `deprecated: true` in the
   schema and, on its answers below 400, `Deprecation: @<seconds>` and
   `Link: <link>; rel="deprecation"`. Once removal is decided, `sunset=` (at least
   90 days after `since`) adds `x-sunset` and `Sunset: <HTTP date>`, and a release
   ships with it before the removal. Never on an error, so a non-member's 404 stays
   an unknown slug's, headers included.

   > Amended on 2026-12-28, [below](#amended-2026-12-28-the-notice-starts-with-100): the notice is
   > promised from 1.0.0 on.
4. **Measured cheaply.** Each use by an authenticated caller (a scanner or an
   anonymous 401 is not a client) of a deprecated operation, and of a request
   parameter marked with `core.deprecation.deprecated_parameters(...)`, logs one
   INFO line (`deprecated operation used` or `deprecated parameter used`) with the
   route, the method, a person's membership id or an API key's id and prefix
   (never the key: ADR 0039), and the parameter; the organization is on every
   line already. A deprecated
   response field cannot be measured (a client reads it or not, Pulse cannot
   tell): its removal is decided on the notice alone.
5. **Communicated three ways.** The headers, the schema's `deprecated` flag and
   `x-sunset`, and a "Deprecated" section in every release's notes (README,
   Releases, Cutting one), empty or not.
6. **The version line.** Pulse stays below 1.0 until it is released or handed over;
   1.0.0 comes then. Below 1.0 a break takes a new minor (0.2 to 0.3), from 1.0 a new
   major, and CI lets oasdiff's errors through only then. From the first client API
   key on, the deprecation policy holds whatever the number: a version bump signals
   a break, it never replaces the notice. `compat_removals.py` runs whatever the
   version.

   > Amended on 2026-12-28, [below](#amended-2026-12-28-the-notice-starts-with-100): before 1.0.0 a
   > marked break needs no notice.
7. **No `/v1/` prefix.**

## Known limits

- Pulling the baseline's image from ghcr.io (`packages: read`, the lower-cased
  repository name) has not run before v0.2.0 exists. The first pull request after
  the tag runs it; if it fails, every compat run fails until it is fixed.
- `compat_removals.py` checks operations; a field removed under a new version line
  is checked by review against the notice (B3), not by CI (its sunset is, since
  2026-12-28).

## Not built (over-engineering at this stage)

Per-migration compatibility manifests, automatic rollback orchestration, online
schema-change tools, blue/green deployment, a contract-testing framework.

## Consequences

- A feature that removes or renames a column takes two releases, and its second
  half waits for the first to be released: the drill fails a contract merged
  before its expand shipped.
- CI takes 2 to 4 minutes more, in parallel with `ci`, once a baseline exists. The
  drill measured 161 s on a laptop through Docker Desktop (seed 10 s, old code on
  the new schema 28 s, new code 60 s, rolled back 61 s).
- The `compat` job and the release's `ci` job have `packages: read`.
- `schema_releases` is a new public table (`orgs.0009`, additive: the previous
  release ignores it). Each run writes two statements per schema.
- The planned stop's check sees only processes holding a connection; `make down` is
  the real guard (ARCHITECTURE.md, known limits).
- The webhook payload is promised but not checked: it is not in the OpenAPI schema.
  Follow-up: a JSON schema of the payload, diffed against the last release in CI.
- The README's per-version rollback recipes are gone: they covered steps between
  commits of `main`, never between releases. ADRs 0034, 0037 and 0038 keep their
  reasoning, and git their text.

## When to revisit

- The drill takes more than 10 minutes: run it on release tags only, or on pull
  requests that change migrations.
- One release's `migrate_all` takes more than 10 minutes while the old code serves
  (with nothing to apply, 44 s at 413 organizations and 144 s at 1,023: ADR 0026, amended 2026-12-27): a
  migration then holds locks long enough to matter; batch it across releases.
- More than one planned stop in a quarter: the expand/contract rules are not
  working, or an online schema-change tool is needed.
- A client needs an old shape past its sunset: versioned URLs, one schema per
  version (ADR 0028's signal too).
- More than one api replica, or a move to Kubernetes: rule A1 holds as it is, with
  `migrate_all` as a pre-upgrade job; the drill should then run the replicas mixed.
- A rollback further than one release is needed: a restore is the answer today
  (docs/RESTORE.md).
- Metrics and paging arrive: a failed `migrate_all` (its ERROR line, a
  schema left `migrating`) pages.
- The registry moves (the image's name is `ghcr.io/<repository>`): the drill pulls
  from where `release.yml` publishes.
- oasdiff blocks a change the team judges compatible more than once a month:
  configure its rules (`.github/oasdiff-levels.txt`) rather than bump versions to get
  past it.

## Amended 2026-12-18: a commit marked breaking lets a break through

Decision B6 let oasdiff's errors through only when `info.version` was already on a new line. The version is typed by
hand, so a breaking pull request bumped it in the middle of a cycle (0.3.0, on 2026-12-14). The owner chose
release-please (2026-12-16): the next number is read from the Conventional Commits since the last release, and the
version moves only in its release pull request. Under B6 alone, every breaking pull request before that one would
fail `compat`.

| Option | Gives | Costs |
| --- | --- | --- |
| Keep the bump by hand; release-please follows a `Release-As:` footer | `compat` unchanged | two sources of the number; release-please proposes what the commits say, and a hand bump it disagrees with has to be repeated in a footer |
| The version from the tag at build time | never typed | rejected in [ADR 0020](0020-ci-and-releases.md)'s 2026-11-25 amendment: the committed schema could only hold a placeholder |
| **A commit since the baseline marked breaking also lets a break through (chosen)** | one mark, in the commit that breaks, opens the gate and sets the number; a version already on a new line (a release pull request, a hand bump) still passes as before | the author must mark the break; a mark on a change that breaks nothing costs a MINOR bump; once one marked commit is on `main`, a later unmarked break passes too until the release |

- **The mark** is Conventional Commits 1.0's, as release-please reads it: `!` before the colon and space of the first
  line (`feat!: `, `fix(api)!: `; a scope is never empty), or a body line starting `BREAKING CHANGE: ` or
  `BREAKING-CHANGE: `. The word alone, in the subject or mid-line, is not a mark, nor is a `fixup!` or a revert's
  quoted subject.
- **Only while the version is the baseline's.** The mark stands for the number the next release will take. Once
  `info.version` has moved (a release pull request, a hand bump), it is the release's number and B6 decides alone: a
  PATCH, or from 1.0 a MINOR, allows no break, whatever was marked.
- **The commits read** are `git log <baseline>..HEAD`: on a pull request, GitHub's merge ref, so the pull request's
  own commits and those merged to `main` since the release. With `COMPAT_BASELINE` given, the same range from it.
- `compat_baseline.py` prints `breaking_allowed=true` when the version is on a new line, or is still the baseline's
  and a commit is marked, and the run's summary names which: the version, or the first marked commit's short SHA and
  subject.
- Unchanged: `compat_removals.py` and the deprecation policy hold whatever the mark (B3, B6; replaced on 2026-12-28 by
  [the amendment below](#amended-2026-12-28-the-notice-starts-with-100) for versions below 1.0.0); `PREVIOUS_RELEASE` is
  still required on a version bump; the migration check and the drill do not read the mark.
- AGENTS.md, _Git and pull requests_, makes marking a rule: a change that breaks a client or needs an operator's
  action is marked, with a footer saying what to do.

Known limits:
- The gate stays open from the first marked commit to the release: a later break that nobody marked passes `compat`.
  oasdiff still prints it, as text and as annotations on the pull request, and review reads them.
- A commit's text cannot be corrected once it is on `main`: a wrong mark stays, and a missing one is caught only by
  oasdiff (API) or review (everything oasdiff cannot see, such as a webhook payload or an `.env` change).

When to revisit:
- A non-conventional commit, or a break without its mark, reaches `main`: add a commit-message check to CI on pull
  requests (none today: the 288 commits from v0.2.0 to 2026-12-18 all follow Conventional Commits).
- A release ships an unmarked break that a marked one let through: narrow the range to the pull request's own
  commits.

## Note 2026-12-28: what a release and a rollback do cost

Option A of _The order of a release_ says "Nothing answers 500, no check is lost". That holds for the migrations. It does
not hold for the rest of the roll, measured from v0.2.0 and back ([DEPLOY.md, _Tried on_](../DEPLOY.md#tried-on)):

- **Checks are lost while `worker` is replaced.** The old one finishes the checks it is running, up to 80 s, and starts no
  other. Monitors checked every 10 s waited 17 to 20 s between two checks, and 34 to 36 s when two checks took 20 s.
- **The API answers nothing while `api` is replaced**: about 5 s, and up to 30 s more while a slow request finishes.
- **A release that changes the `postgres` or `redis` image restarts them**: for a few seconds some requests answer 500, and
  a check or an alert may be lost.

And "a rollback is the previous image" means its protections too: what was added since is gone until the next upgrade. The
upgrade notes of a release say which, and what to do meanwhile
([v0.2.0's](../upgrade/from-v0.2.0.md#rolling-back-to-v020-takes-protections-away)).

The decision stands: the other two options cost more. When to revisit: a customer whose monitors or status page cannot
miss 35 s at a release; two `api` and two `worker` containers replaced in turn would then be the change to weigh.

## Amended 2026-12-28: CI's rules are B2's

oasdiff ran with its own severities, and the job failed on its errors only. Each kind of change B2 names was tried
with the pinned 1.41.0 on a changed copy of `docs/openapi.yaml`:

| Change | Before | Now |
| --- | --- | --- |
| An endpoint or an answer's required field removed or renamed; a new required request field; a narrower range; a changed type or success status; an authentication scheme removed or newly asked for | fails | fails |
| An answer's optional field or header removed | passes | fails |
| A request field or parameter removed or renamed | passes (a warning) | fails |
| A request enum's value removed | fails, or passes as a warning when the field has a description of its own (drf-spectacular then writes an `allOf`) | fails |
| A parameter enum's value removed | fails | fails |
| An answer enum's value removed | passes | fails |
| A pattern changed on a request field or a parameter | passes (a warning: oasdiff cannot tell whether it is narrower) | fails |
| An error status removed or changed | passes | fails |
| A success status added to an operation that had another | passes | fails |
| An error's body changed | fails | fails |
| A route made public | passes | fails |
| Any of these on an operation the last release marked `x-stability-level: draft` or `alpha` | passes, except the operation removed (`compat_removals.py`) | fails |
| Something removed that was deprecated without a sunset | passes (an operation fails in `compat_removals.py`) | fails |
| A field or parameter given a sunset less than 90 days ahead after it was deprecated, or in the change that adds it | passes | fails (`compat_removals.py`) |

And what B2 does not call breaking:

| Change | Before | Now |
| --- | --- | --- |
| An answer enum's value added: in neither list of B2 | fails, or passes as a warning inside an `allOf` | passes |
| A description added to a field that is an enum or an object | fails on a request, passes on an answer | passes |
| A limit raised on a field that answers have too, such as a longer name | fails | fails |
| Something deprecated, its sunset not decided yet (B3 allows it) | fails | fails |

| Option | Gives | Costs |
| --- | --- | --- |
| Keep oasdiff's severities; review catches the rest | nothing to maintain | the promise rests on someone reading a warning in a green job |
| Fail on warnings only (`--fail-on WARN`) | one word | what oasdiff only informs of (an answer's enum value or an error status removed) still passes; an answer enum's value added always fails |
| **Fail on warnings, and oasdiff's own severity file for the rest (chosen)** | B2 as written; an unknown rule name in the file stops the job, so an oasdiff update cannot drop one silently | 14 lines to check at an oasdiff update; a change oasdiff cannot judge needs the breaking mark or another way to write it |
| A script of our own | any rule | rejected above, for the same reason |

- **The files.** `.github/oasdiff.yaml` holds the options and names `.github/oasdiff-levels.txt`, the severities. The job
  names the first with `--config`, so oasdiff looks for no configuration elsewhere in the checkout. Both are under
  `.github/`, where a change needs a security review. `tests/test_compat_breaking.py` holds the options word for word and
  the two rules that are lowered: another option, or another rule lowered, fails it.
- **`flatten-allof`** compares a field that has a description of its own as the enum or object it refers to. Without it,
  adding a description fails as a type change.
- **`stability-level: draft`** compares every operation. By default oasdiff leaves out those marked draft or alpha, and
  the mark comes from the schema itself.
- **The 90 days of a field or parameter.** oasdiff checks a sunset that comes with the deprecation or moves earlier. It
  says nothing of one added later or already on a new field, nor, once that date has passed, of the removal: two
  releases could take a field away with no notice, unmarked. `compat_removals.py` now asks 90 days of every sunset it
  has not seen, whatever the version. It counts from the day CI runs, since nothing records when a field was deprecated:
  one deprecated long before still gets 90 days from its date. An operation's sunset stays with
  `core.deprecation`, which has `since`.
- **The test** tries each kind of change with the binary the job has just downloaded, before the comparison.
- **What it would have cost.** Of the 60 commits that changed `docs/openapi.yaml` from v0.2.0 to 2026-12-28, 2 add a
  break against v0.2.0, the same 2 as under the old rules.

Known limits, for review:
- What is removed after its `x-sunset` has passed: oasdiff reports only an answer's optional field, so the missing
  breaking mark is not caught for the rest. The notice itself was given.
- Deprecating something before its sunset is decided fails, though B3 allows it: it needs the breaking mark, or a sunset
  from the start.
- A raised limit on a field that answers have too needs the breaking mark, though B2 names it nowhere.
- A schema component renamed while one of its fields has less than 90 days left: the field looks new, so its sunset
  has to be moved, or the rename has to wait.
- An enum value added to an answer, and a changed default: B2 names neither, and CI lets both pass. Everything the schema
  does not say: the order of answers, the meaning of a field or a status, texts, the webhook payload.
- From the first commit marked breaking to the release, any break passes (amendment of 2026-12-18): the job then only
  prints it. A field's sunset is still checked, not whether the field waits for it.

When to revisit:
- A field has to be deprecated before its sunset is known: the four `*-deprecated-sunset-missing` rules can be lowered,
  since `compat_removals.py` holds the 90 days by itself.
- oasdiff is updated: run `tests/test_compat_breaking.py` with the new binary, and read `oasdiff checks changelog` for new
  rules.

## Amended 2026-12-28: the notice starts with 1.0.0

B3 and B6 promised 90 days and one release of notice from the first client API key on, whatever the version. The
owner decided that every release before 1.0.0 is a beta: a break of the API or of the webhooks is allowed there when it
is marked and the upgrade notes say what a client must do. The 90 days and one release are a promise from 1.0.0 on.
[Semantic Versioning](https://semver.org/#spec-item-4), rule 4, says the same of `0.y.z`: anything may change.
What a client may rely on is in the README, [_Compatibility_](../../README.md#compatibility), and nowhere else.

**Effective** with the first release after v0.2.0. v0.2.0's README promised the notice at any version, so that release's
upgrade notes say the promise is withdrawn. No individual notice is broken: v0.2.0 deprecated nothing.

**Not part of it**: part A. Migrations still work with the previous release, and a rollback is still the previous image.

What CI does with an operation removed without a sunset, the one case its checks refused that is now allowed:

| Option | Gives | Costs |
| --- | --- | --- |
| Leave `compat_removals.py` as it was | an operation removed by accident always fails | every allowed removal fails too; the way past it is a sunset 90 days ahead, the promise just withdrawn |
| Skip the script below 1.0.0 | the least code | a sunset a beta did announce could be cut short unseen |
| **Below 1.0.0, an operation without a sunset may go, with a warning; everything else as before (chosen)** | the decision, no more; an operation still cannot go before the sunset the last release announced | once a break is allowed (a marked commit, or a version on a new line), an operation removed by accident is a warning in a green job, and so is one whose announced sunset an earlier beta took back: review of `docs/openapi.yaml` has to catch both |

- **The version compared is this commit's**, not the last release's: 1.0.0 itself removes nothing that was not
  announced. An operation meant to go without notice goes in a `0.` release before it. One removed after the last `0.`
  release fails only in 1.0.0's release pull request: put it back, or release another `0.` first.
- **A sunset is still at least 90 days**, at any version: `core.deprecation`, `compat_removals.py` and oasdiff refuse a
  shorter one. That blocks no allowed break, since a beta may remove without giving a date.

When to revisit, before 1.0.0 is released: CI does not yet hold all of what 1.0.0 promises. Due by then:
- **That the notice was released.** `since` and `x-sunset` are dates someone types. Nothing checks that a release
  carried them 90 days before the removal.
- **An announced sunset taken back or moved earlier.** `compat_removals.py` reads an operation's sunset only when the
  operation is gone. If a beta takes the sunset back, the next may remove the operation with a warning only: only review
  sees it. At any version, an earlier date is only printed, by oasdiff, once a break is allowed. Nothing is deprecated
  today, so no client is concerned yet.
- **A field or parameter removed without notice, or before its sunset.** When a break is allowed, oasdiff only prints it,
  and `compat_removals.py` looks at operations only.
- **One mark lets every break through.** From the first marked commit to the release, and on any new version line, a
  second break that nobody marked passes.
- **Webhooks.** Their body, headers and signature are not compared with the last release, and nothing in a request
  announces a change.
- **Not decided: a new value in a fixed list** (an enum of an answer). CI lets it pass, and a client that handles only
  the values it knows may fail.
- **Not decided: an exception for security**: whether a fix may break without the notice, who allows it, and what
  clients are told.
