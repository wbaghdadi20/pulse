# 41. Releases that stay compatible: migrate first, expand then contract, an API that only grows

- Status: accepted and built, 2026-12-10. The owner decided the version line (stay
  below 1.0 until Pulse is released or handed over), the notice (at least 90 days
  and one release) and the planned stop as the announced fallback; the rest are
  engineering choices, each with its options below.
- Amends: [ADR 0026](0026-schema-per-tenant.md) (rule 3, a template ahead of the
  code is cloned), [ADR 0020](0020-ci-and-releases.md) (the `compat` job),
  [ADR 0028](0028-api-documentation.md) (versioned URLs).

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

Migrating first raises one more problem, found while planning: a clone of the
template records the code's migrations from disk, so old code refused a template
that a newer release had migrated (ADR 0026, rule 3). Every signup during a release
would answer 503, and every signup after a rollback, until the template was taken
back by hand.

The only release, v0.1.0, has no organizations; `migrate_all` refuses its database.
The first release anything can be compatible with is v0.2.0, not tagged yet.

## Options: the order of a release

| Option | Gives | Costs |
|---|---|---|
| Code first, then `migrate_all` (as the README said) | No rule on migrations | 500s and lost checks in every organization until its schema is migrated; rollback by hand |
| A planned stop on every release | Any migration is allowed | Minutes without checks, API or status pages for every client, every release |
| **Migrate first, while the previous release serves; then roll the code (chosen)** | Nothing answers 500, no check is lost; a rollback is the previous image | Every migration must work with the previous release's code: removing or renaming takes two releases |

## Options: how compatibility is proven

| Option | Gives | Costs |
|---|---|---|
| The previous tag's whole test suite against the new schema | The most code paths | pytest-django builds its own database from the old code's migrations; the migration tests roll schemas back; the schema tests compare exact names. Mostly false failures, and a venv per tag |
| **A release drill with the real images (chosen)** | The production order itself: the previous image seeds and serves, the new `migrate_all` runs under it, the old code answers again, the new code replaces it, the previous image comes back and its `migrate_all` must apply nothing | Covers what its smoke calls (signup, login, teams, monitors, check now, uptime, status page, a scheduled check); about 2 to 4 minutes in a parallel job |
| **A static rule on new migrations (chosen, with the drill)** | Fails an unmarked drop, rename, `uq_` constraint removal or `NOT NULL` column without a database default, before anything runs, and points at the rule | Judges operations, not what the old code reads: the drill decides |

## Options: the signal for a migration that cannot be split

| Option | Gives | Costs |
|---|---|---|
| **A registry, `PLANNED_STOPS` in `migrate_all.py`, beside `PREFLIGHT_CHECKS` (chosen)** | One place to look, as for the preflight; the preflight names it; `migrate_all` refuses while another client is connected | A line to add, kept by review and by a test that each entry names a migration of the code |
| An attribute on the Migration class | Local to the migration | Nothing else in Pulse reads migration attributes; `migrate_all` would have to load every migration |
| Release notes only | Nothing to build | Nothing enforces it: an operator who skips the notes runs it under live traffic |

## Options: API versioning

| Option | Gives | Costs |
|---|---|---|
| A path prefix (`/v1/`) | A break can run beside the old shape | Two of every route, test and schema from the first break on; every client URL changes once now |
| A header or media-type version | Same, without new URLs | The same doubling, and harder to see in logs and docs |
| **No version in the request; additive changes within a version line, deprecation before removal (chosen)** | One API, one schema; clients change only when something they use is removed, with notice | A break needs a new version line and notice; a client that cannot move before a sunset is not served |

## Options: the breaking-change check

| Option | Gives | Costs |
|---|---|---|
| **oasdiff (chosen)** | Reads OpenAPI 3.0; knows `deprecated` and `x-sunset` (a removal before the sunset fails); one static binary, pinned and checked by SHA-256 | Sees only the schema: statuses' meaning, the order of answers and the webhook payload stay with review |
| openapi-diff | Similar rules | A JVM in CI |
| A script of our own | Exactly Pulse's rules | Reimplements oasdiff's, and keeps them up to date |

## Options: the deprecation signal

| Option | Gives | Costs |
|---|---|---|
| **`Deprecation` (RFC 9745) and `Sunset` (RFC 8594) headers with a `Link` to the notice, and `deprecated` in the schema (chosen)** | Standard; a script or a gateway can watch for them; the schema shows it in `/docs` | Headers name an operation, not a field: a deprecated field is marked in the schema and the release notes only |
| A field in every body | Visible in any client | Changes every answer's shape |
| Docs only | Nothing to build | Scripts never read docs |

## Decision

**Database.** A release migrates first and rolls the code after: `make preflight`,
then `make up` (`migrate_all` in a one-off container of the new image while the
previous one serves, then `up -d --wait`). Every migration follows these rules from
v0.2.0 on:

1. **Expand, then contract.** A release's migrations work with the previous
   release's code: they add tables, nullable columns, columns with a constant
   `db_default` (Django drops a plain `default=` from the database, so the old
   code's INSERT would fail), indexes (concurrently on `checks` and `check_hours`),
   and constraints the previous release's validation already enforces. Removing or
   renaming takes two releases: release N stops reading the column and drops it
   from the model state only (`SeparateDatabaseAndState`, its `state_operations`,
   after making it nullable or giving it a `db_default` if it is `NOT NULL`);
   release N+1 drops it, marked `# contract:`. A rename is add, copy, then drop the
   old one, across two releases.
2. **No table rewrite while the old code serves.** A volatile default, a type change
   or a repair under `LOCK TABLE` on a large table is a planned stop, or a batched
   backfill over releases (ADR 0003, amended 2026-11-24).
3. **The planned stop, the announced fallback.** A migration that cannot be split is
   registered in `migrate_all.PLANNED_STOPS` with its reason. The preflight fails,
   naming it; `migrate_all` refuses while another client is connected, then prints
   `Planned stop: <migration>: <reason>` and migrates. Clients are told first.
4. **Marking.** Each contracting operation in a new migration carries
   `# contract: <why the previous release no longer needs it>` on its line or the
   line above; `check-migrations.py` fails one without it.
5. **Celery messages.** During the roll, the new worker runs tasks the old beat
   queued, and after a rollback the reverse: a task's name and arguments stay
   accepted for one release (new arguments optional, a removed task kept as a stub
   for a release). Review only.
6. **Releases come from `main` only** (ADR 0020).
7. **A rollback is the previous image.** Its `migrate_all` applies nothing; one
   release back at a time.

A template ahead of the code is cloned, and the clone gets the template's migration
records (ADR 0026, amended 2026-12-10), so signups work during a release and after
a rollback.

**Proof.** CI's `compat` job compares every commit with the newest `vX.Y.Z` tag it
contains, other than its own, at or above v0.2.0: `oasdiff breaking` on the schema,
`check-migrations.py --since <tag>` on new migrations, and the release drill
(`.github/compat_drill.sh` with `.github/compat_smoke.py`). With a planned stop due,
the drill stops the previous release before migrating and warns. Until v0.2.0 is
tagged the job says there is nothing to compare, and passes.

**API.** Within a version line the API only grows: new endpoints, new optional
request fields, new response fields, new error answers for new input; clients
ignore fields they do not know. Breaking (a new version line): removing or renaming
an endpoint, field or enum value; a new required request field; a narrower range; a
changed type, status, error shape, authentication or order of answers; a changed
alert webhook payload. Pulse stays below 1.0 until it is released or handed over:
until then a break needs a new minor (0.2 to 0.3), from 1.0.0 on a new major; CI
lets oasdiff's errors through only then. A deprecated operation is marked with
`core.deprecation.deprecated(since=..., sunset=..., link=...)`: `deprecated: true`
and `x-sunset` in the schema, and on its answers below 400 `Deprecation: @<seconds>`,
`Sunset: <HTTP date>` and `Link: <link>; rel="deprecation"`. Never on an error, so a
non-member's 404 stays an unknown slug's, headers included. The sunset is at least
90 days and one release after the deprecating release; removal comes at the earliest
in the first release after it. No `/v1/` prefix.

## Consequences

- A feature that removes or renames a column takes two releases, and its second
  half waits for the first to be released: the drill fails a contract merged
  before its expand shipped.
- CI takes 2 to 4 minutes more, in parallel with `ci`, once a baseline exists. The
  drill measured 1 min 51 s on a laptop through Docker Desktop.
- The `compat` job and the release's `ci` job have `packages: read`.
- The planned stop's check sees only processes holding a connection; `make down` is
  the real guard (ARCHITECTURE.md, known limits).
- The webhook payload is promised but not checked: it is not in the OpenAPI schema.
  Follow-up: a JSON schema of the payload, diffed against the last release in CI.
- The drill calls only what the floor release (v0.2.0) has; it grows when the floor
  moves.
- The README's per-version rollback recipes are gone: they covered steps between
  commits of `main`, never between releases. ADRs 0034, 0037 and 0038 keep their
  reasoning, and git their text.

## When to revisit

- The drill takes more than 10 minutes: run it on release tags only, or on pull
  requests that change migrations.
- One release's `migrate_all` takes more than 10 minutes while the old code serves
  (ADR 0026 measured 3.1 s per 100 organizations with nothing to apply): a
  migration then holds locks long enough to matter; batch it across releases.
- More than one planned stop in a quarter: the expand/contract rules are not
  working, or a migration tool that rewrites online is needed.
- A client needs an old shape past its sunset: versioned URLs, one schema per
  version (ADR 0028's signal too).
- More than one api replica, or a move to Kubernetes: rule 1 holds as it is, with
  `migrate_all` as a pre-upgrade job; the drill should then run the replicas mixed.
- The registry moves (the image's name is `ghcr.io/<repository>`): the drill pulls
  from where `release.yml` publishes.
- oasdiff blocks a change the team judges compatible more than once a month:
  configure its rules rather than bump versions to get past it.
