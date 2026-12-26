# 26. One Postgres schema per organization, with django-tenants

- Status: accepted, amended 2026-11-24 (Tenancy, "Cost of a request, then to main"),
  2026-11-25, 2026-11-27 and 2026-12-02 (Teams, "Teams and the monitors they own": teams in each organization's schema, ADR 0034;
  "No credentials in monitor URLs": `migrate_all`'s preflight, ADR 0036), and
  2026-12-27 (what creating an organization costs, measured again)
- Date: 2026-11-19 (Tenancy, "Spike: one schema per organization"), accepted 2026-11-20 ("Organizations and their schemas")

## Context

Each customer becomes an organization, and the Tenancy task decided to keep organizations
apart by giving each one its own Postgres schema. Before building on it, the spike
had one day to check that it works with what Pulse already has (the API, Celery,
beat's claim, the Redis locks and cache, the test suite) and to measure what it
costs. The thresholds were: creating a tenant under 2 s, beat's tick at 100 tenants
under 1 s, the suite under twice today's time, and no test that passes alone but
fails in parallel. If one were missed, the decision would be reopened. The spike is
the branch `spike/tenancy-schemas`, never merged; "Organizations and their schemas" built the decision.

## Options

| Option | How tenants are kept apart | Gives | Costs |
| --- | --- | --- | --- |
| Shared tables with `organization_id` | a filter in every query | simplest; one migration run | one forgotten filter is a leak |
| **One schema per tenant** (decided in the Tenancy task, confirmed here) | Postgres's `search_path` | a forgotten filter cannot leak; a tenant is one schema to drop or export | migrations per tenant; every task carries its tenant |
| One database per tenant | separate databases | strongest | connections and backups per tenant |

| Creating a tenant's schema | Inside the signup transaction? |
| --- | --- |
| Run its migrations | **No**: migration 0011 uses `AddIndexConcurrently`, which Postgres refuses inside a transaction |
| **Clone a template schema** | Yes |

For the reference from a tenant row (a monitor) to a person, decided in the Tenancy task:

| Option | Gives | Costs |
| --- | --- | --- |
| A foreign key to `public.users` (the spike) | the database refuses an unknown user | proves an account, not membership here; deletes in `public` blocked by every tenant; a tenant schema is not self-contained |
| A foreign key to `public.memberships` | proves a membership exists | still not that it is this organization's; the same cross-schema costs |
| **A membership id with no database constraint** | each schema stands alone; `public` rows can be removed without visiting tenants | nothing in the database stops a dangling or foreign id: the services do |

## Decision

**Schema per organization** with `django-tenants==4.1.3` (4.0.6 until 2026-12-10) and
`tenant-schemas-celery==5.0.0`, path routing under `/t/<slug>/`, tenants created by
**cloning** a template schema.

- Shared, in `public`, among others: auth, contenttypes (so a clone copies no rows),
  `accounts`, and `orgs` with `Organization` (`TenantMixin`, its public row from
  `orgs.0002`) and `Membership`. Tenant app: `monitors`. No `Domain` model: the
  middleware finds the schema by slug; the library's `create_tenant` and
  `create_domain` commands do not work (organizations come from signup or the seed).
- **The slug** never changes (`Organization.save` refuses it) and is checked before
  any SQL (`orgs/slugs.py`): 3 to 40 lowercase letters, digits and single hyphens, a
  letter first, not reserved. No underscore, so the schema name (`org_` and the slug
  with `_` for `-`) is never two slugs' nor a schema that is not an organization's.
  SQL that names a schema, table or constraint uses `psycopg.sql.Identifier`.

  > Replaced on 2026-11-27 by [ADR 0033](0033-organization-identity-and-slug-lifecycle.md): a
  > schema is `org_` and the organization's integer id. The slug is only its name in URLs.
- **Signup** (`accounts.services.signup`) creates the user, the organization (row
  and cloned schema) and the owner's membership in one transaction: DDL is
  transactional, so a failure at any step leaves no account, row or schema.
- **A monitor is assigned to a membership**: `Monitor.assignee` is a
  `ForeignKey(Membership, null=True, on_delete=DO_NOTHING, db_constraint=False)`:
  joins work, Postgres enforces nothing. Every service that stores an assignee calls
  `orgs.members.require_active_member`, which refuses a membership that is missing,
  inactive (no account) or another organization's. `Membership.user` is `SET_NULL`.
- **Monitor names are unique in the schema** (`uq_monitor_name`), so in the
  organization: a monitor changes assignee, never organization.
- **Requests**: `config/urls_public.py` holds `/health`, `/ready`, `/signup`,
  `/login`; `config/urls.py` the tenant URLs. The token's user comes with the
  caller's active membership in one query (`orgs.members.active_membership`).
  `orgs.permissions.IsMember` answers 404 to a non-member, after the 401 for no token.
- **Tasks**: with `tenant_schemas_celery.app.CeleryApp` a message carries the schema
  it was queued from and runs there. The tick and the roll-up visit each
  organization; one failing is logged with its slug, does not stop the others, and
  the task fails at the end naming them. Locks are `lock:<schema>:monitor:<id>`;
  cache keys start with the schema, rate-limit counters do not.
- **Migrations**: `manage.py migrate_all` migrates `public`, the template, then every
  organization oldest first, and stops at the first schema that fails, naming it.

With these changes to the library's defaults:

1. **After a clone, restore the template's constraint names** (amended 2026-12-10,
   below: fixed upstream, the step stays as a guard). Up to django-tenants 4.0.x the
   clone function (pg-clone-schema) gave UNIQUE constraints Postgres's default names
   (`uq_monitor_name` became `monitors_name_key`), and violations are mapped to 409s
   by name: a duplicate name was a 500. `restore_constraint_names` renames them back;
   `tests/orgs/test_schemas.py` compares a clone with the template.
2. **Clone, not migrate**, because signup is one transaction.
3. **Clone only a template that matches the code exactly, and never one being
   migrated.** A clone records the code's migrations without running them
   (`TENANT_CREATION_FAKES_MIGRATIONS`): from a template behind, it would lack one
   recorded as applied; from one ahead (old code serving during a deploy), it would
   hold one recorded as not applied, which `migrate_all` then fails on. Unless the
   template's applied tenant migrations equal those on disk, `TemplateNotReady`, a
   503 with `Retry-After: 30`, its detail logged only. An advisory lock, exclusive in
   `migrate_template` and shared by clones, keeps them apart. `NODATA` copies no row.

   > Replaced on 2026-12-10 by [ADR 0041](0041-releases-that-stay-compatible.md): a template
   > at most one release ahead of the code, fully migrated, is cloned too.
4. **Pulse's own middleware** (`orgs.middleware.TenantMiddleware`): slug to schema
   name cached in the process, nothing else (not the organization's id: a slug
   freed by a deletion must not let its old members in; replaced by _Amended
   2026-11-27_, where the schema name holds the id), the URLconf built once per
   slug, nothing read outside `/t/`. A slug that cannot be one is a 404 without a
   query; its 404 is a non-member's, headers included (after `CommonMiddleware`).
5. **`TENANT_LIMIT_SET_CALLS = True`** (or every query has its own `SET`) and
   **`CELERY_TASK_TENANT_CACHE_SECONDS = 60`** (or every task loads its tenant row).
6. **`TENANT_REJECT_EXISTING_SCHEMA = True`**: a new organization never takes over a
   schema that is already there, which would hand it whatever that schema holds.
7. **The schema is created by `create_organization`, not by saving the row**
   (`auto_create_schema = False`). The library's save cleans up a failed clone
   inside the already aborted transaction, so its own error replaced the clone's.
8. **Organizations are created one at a time, and a signup waits a bounded time.**
   Every clone takes a second advisory lock exclusively: without it, concurrent
   first clones all ran `CREATE TYPE public.cloneparms` and all but one failed. Signup
   opens its transaction with `orgs.services.bounded_lock_waits()`: `lock_timeout`
   from `PULSE_SIGNUP_LOCK_TIMEOUT_MS` (2000, 100 to 30,000) from the first
   statement, so the user's INSERT cannot wait without limit on another signup's
   uncommitted row with its email either. Past it, `OrganizationsBusy`, a 503 with
   `Retry-After: 5`. The advisory locks stay after the password hash. The loser of a
   race for one slug waits for the winner's commit, then gets a 409.
9. **One locked organization does not hold up the tick.** `monitors.claims.claim_due`
   first sets `lock_timeout` to `CLAIM_LOCK_TIMEOUT_MS` (1000) for its transaction:
   `SKIP LOCKED` skips locked rows, not a locked table (a migration's `LOCK
   TABLE`). That organization fails the tick, logged; the others are claimed.
   `enqueue_due_checks` has a hard `time_limit` of 60 s (a soft limit's exception
   would be caught by the loop), and beat's entry `expires` after 10 s, its period.

## Measurements

On one machine (16 CPUs), the spike's stack and then another. Medians, unless a
range is given. The library's middleware then read a `Domain` table, gone since.

| What | Measured |
| --- | --- |
| Suite before tenancy (main at 215f96e) | 583 passed; parallel 7.78, 6.98, 7.13, 7.57 s (first run 18.42 s, creating the databases); serial 11.97 s; parallel with new databases 8.11 s |
| `GET /monitors/` before tenancy | 3 queries: the user, COUNT, the page (2 with `?after=`) |
| Creating a tenant, about 100 present, 9 runs each, alternated | migrate (13 migrations) 154.5 and 154.9 ms; clone with the names restored 156.5 and 161.9 ms; clone before that fix 127.2 ms (7 runs). The renames take about 30 ms |
| A whole signup in 1.2 (hash, user, clone, renames, a `Domain` row then, membership) | 161.6 ms over 9 runs |
| 25 signups at once | 17 created, the slowest after 2.75 s; 8 answered 503 after waiting 2 s. Before the clone lock, 6 at once: 1 created |
| Tick, 2 tenants, 3 monitors each | 7.6 ms every monitor due, 3.3 ms nothing due |
| Tick, 100 tenants, 300 monitors | 348.2 ms due, 118.3 ms idle; with `TENANT_LIMIT_SET_CALLS` off 361.3 and 118.1 ms; one schema with 300 monitors, as before tenancy, 141.6 ms due |
| Tick on the running worker, 100 tenants, checks running | 0.52, 0.40, 0.39, 0.38 s, 300 queued each |
| Idle tick, 2 organizations, after 1.2, 500 runs twice | 3.07 and 3.14 ms before the claim's `lock_timeout`, 3.41 and 3.42 ms after |
| `GET /t/<slug>/monitors/`, two monitors | 6 queries with the library's middleware (`SET` public, the domain and organization, `SET` tenant, user and role, COUNT, page); 4 with Pulse's (`SET` tenant, user with membership, COUNT, page); 8 and 6 with `TENANT_LIMIT_SET_CALLS` off. The first request for a slug in a process adds 2; `/health` makes 0 |
| Its latency in-process, 5 x 300 requests | 4.18 ms with the library's middleware, 3.51 ms with Pulse's |
| `migrate_all` with nothing to apply | the template 0.82 s, 100 tenants 3.10 s |
| The spike's run of the old suite in a tenant | 564 passed, 31 failed the same way four times, all understood (10 tenant URLs with a plain client, 9 other users not members, 9 query counts one short, 2 lock keys, 1 middleware order); 7.1 s against 7.35 s parallel, 12.4 s against 12.0 s serial |
| Suite in 1.2, inside acme | 751 passed, 1 expected failure; parallel 9.1 to 11.6 s over eight runs; serial 21.8 s; parallel with new databases 10.9 s |
| Suite after 1.2's corrections, inside acme | 780 passed, no expected failure; parallel 9.0 and 9.1 s, with new databases 10.5 s twice; serial 22.2 to 28.7 s over six runs (23.5 and 23.9 s in the last two) |

Each tenant costs about 1.2 ms of an idle tick (a transaction, `SET search_path`, the
claim) and about 2 ms with due monitors: the 1 s budget was reached near 850 idle
tenants, or 280 with three due monitors each. The `lock_timeout` adds about 0.15 ms
a tenant: about 750 and 270. Past that, one claim task per tenant, in parallel.

## Threshold verdicts

| Threshold | Measured | Verdict |
| --- | --- | --- |
| Creating a tenant < 2 s | 0.16 s, either way | met |
| Tick at 100 tenants < 1 s | 0.35 s in-process, 0.38 to 0.52 s on the worker | met |
| Suite < 2x today, on the parallel run (_Amended 2026-11-24_) | in 1.2: parallel 1.2x to 1.6x, serial 1.8x. After its corrections: parallel 1.2x; serial 1.9x to 2.4x with 197 tests more (780 against 583), 1.4x to 1.8x per test. In 1.6: parallel 1.0x to 1.2x against this baseline, 2.1x against `main` timed the same day; serial 2.5x to 2.6x | met: judged per test, 1.2x (_Amended 2026-11-24_) |
| No test passes alone but fails in parallel | the same result in every run, serial and parallel | met |

## Consequences

- A forgotten filter cannot leak: a query sees its schema only, and one with no
  tenant runs in `public`, where `monitors` does not exist. Ids repeat.
- A request makes one statement more than before, the `SET search_path`, within
  the Tenancy task's limit of one. Setting it when a connection opens would not remove it once
  connections are kept: one then serves many organizations (the Performance task).
- Only `require_active_member` keeps a dangling or foreign membership id out of a
  tenant (`tests/conftest.py::assignee_problems` checks every organization).
  Deleting a user in `public` never touches a tenant: no API call deletes an
  account, and one deleted from the shell leaves its monitors assigned and checked.
  Removal from an organization, an operator's deactivation of an account and `FOR
  SHARE` on the membership while assigning are built (ADR 0014, amended 2026-12-26);
  deleting an account is for later.
- Signups take turns, one or two a second at most (_Amended 2026-12-27_ below; six
  or seven when this was written): each clone rewrites shared
  objects in `public` (the clone function, 4,600 lines of PL/pgSQL, and its types),
  so they could not run side by side, even with the function installed once. Each
  signup creates a schema that stays; only the limit of 5 a minute per address
  (ADR 0016) bounds them until the Limits task.
- A well-formed slug that does not exist costs one query and a `SET` every time,
  before any rate limit: unknown slugs are not remembered. Since "Requests and the tenancy test" its
  404 is the JSON a non-member gets (ADR 0002, amended), not Django's HTML page.
- The template is migrated with every release, before any signup: `migrate_all`
  does it second. `manage.py migrate` is the library's `migrate_schemas`, which
  skips the template; a signup then answers 503 instead of cloning it.
- A template migration that is not atomic and fails halfway leaves changes that are
  not recorded; code whose migrations match what is recorded (the old code still
  serving) can still clone it. A mark on such a template is for later.
- Do not squash tenant migrations yet: while the replaced files are on disk
  `check_template` refuses every signup (it does not read `replaces`), and deleting
  them before every schema has recorded the squash makes `migrate_all` apply it
  again. `check_template` must learn replacements first.
- Requests have no `lock_timeout` yet: a lock held on one organization's table makes
  them wait. A check's statements end after 10 s, and an organization's checks hold
  a few processes at most since [ADR 0069](0069-fairness-between-organizations.md). `migrate_all`
  (5 s) and the roll-up (1 s, per organization) have one since the backups (ADR
  0029).
- Django's `transaction.on_commit` runs work in whatever schema the connection is
  in at commit; `orgs.tenancy.on_commit` runs it in the one it was called in, ruff's
  `TID251` bans Django's, and Celery's `delay_on_commit` goes through it. A task
  whose schema is no organization's ran in `public` (the library's lookup fails in
  a signal receiver, which Celery only logs): `orgs.worker.OrganizationTask` fails it.
- Tests run inside acme, the tick's, roll-up's and `migrate_all`'s in `public`;
  see `tests/conftest.py`.
- The load test runs in one organization, `loadtest`; against `main` the monitor
  list keeps 94% of its requests a second, five runs a side (_Amended
  2026-11-25_; LOADTEST.md, _Organizations_).
- No incompatibility with Django 6.1.2 or Celery 5.7.0; tenant-schemas-celery's
  `datetime.utcnow()` warns on Python 3.14, once per test where a task loads its tenant.

## When to revisit

- Beat's tick near its 1 s budget: about 750 idle organizations at the 1.35 ms
  each measured above, or Celery's `succeeded in` time for `enqueue_due_checks`
  above 0.5 s. Then one claim task per organization, not another tenancy model.
- `migrate_all` too slow for a release window: 44 s at 413 organizations and 144 s
  at 1,023 with nothing to apply (_Amended 2026-12-27_ below; 3.1 s per 100 when
  this was written). Then migrate organizations in
  parallel, or reconsider shared tables for the largest tables.
- A need to query across organizations (billing, reporting, a support view) that a
  loop over schemas cannot meet: a read model in `public` for that data.
- A customer who needs its own database (contract, data residency): one database
  per tenant for that customer, the option above.
- django-tenants or tenant-schemas-celery without a release for a Django or Celery
  version Pulse needs: Pulse already routes requests itself (item 4) and wraps the
  task class (`orgs.worker`), which is most of what replacing them takes.

## Amended 2026-11-24 (Tenancy, "Cost of a request, then to main")

**The suite's threshold is measured on the parallel run**, `pytest -n auto`, as CI
runs it, and **judged per test**: both decided by the owner. The serial times are
kept as information. Three comparisons:

| Measured on 2026-11-24, one session | `main` at `2631053` (598 tests) | tenancy, "Cost of a request, then to main" (1025 tests) | Ratio |
| --- | --- | --- | --- |
| Parallel, test databases kept | 3.78, 3.78, 3.81, 4.63 s | 7.87, 8.13 s | 2.1x |
| Parallel, new test databases | 4.48, 7.34 s | 10.96 s | 1.5x to 2.4x |
| Serial | 11.79, 11.81 s | 29.89, 30.59 s | 2.5x to 2.6x |
| Parallel, per test | 6.4 ms | 7.8 ms | 1.2x |

Against the spike's baseline in _Measurements_ (`main` at `215f96e`, 583 tests,
measured on 2026-11-19), the parallel run is 1.0x to 1.2x and the serial run 2.5x to 2.6x.
`main`'s serial time is the same as then (11.8 s against 11.97 s), but its parallel
time is about half the spike's: the spike's parallel baseline does not reproduce
today. So against the spike's baseline the threshold is met at 1.0x to 1.2x;
against `main`'s total timed in the same session it is just missed at 2.1x, with
1.7 times as many tests; per test it is 1.2x.

Per test is the fair measure: the limit asks what tenancy costs the suite, and
the total also counts the 427 tests written since for tenancy and other work, which
a suite without tenancy would not have. Per test, each test pays for running
inside an organization (its schema, the `SET search_path`, the fixtures): 1.2x,
**met**.

**The cost of a request, measured.** The load test against `main` before
organizations, the same machine and session, two runs each, with all data in one
organization so every table is as big as before: `GET /t/<slug>/monitors/` served
97% of `main`'s requests a second (the pass mark was 90%), and every endpoint of
the mix 97%. A logged-in request makes one statement more, the `SET search_path`
(the monitor list 4 against 3, uptime over 7 days 4 against 3, over 30 days 5
against 4 with nothing rolled up, as in the load test, 7 against 6 once hours are),
and a cached status page none, 0 against 0. Inside Django a logged-in request
takes about 0.6 ms more. Both marks hold, so this decision stands; numbers
and method in LOADTEST.md, _Organizations: what entering a schema costs_. These
two runs a side were measured again on 2026-11-25 (below), and those numbers
replace them.

## Amended 2026-11-25: the request's cost, measured again

The first comparison could not be repeated: the Compose file it ran with was not
in the repository, it had two runs a side with both stacks up at once, and 70% of
its requests were cached status pages, which tenancy does not touch. It is now
`make loadtest-compare` (LOADTEST.md, _Comparing two commits_): each commit in its
own Compose project and database, five counted runs a side, alternating, one side
stopped while the other runs, 90% signed-in requests, and every run's numbers and
conditions kept in `loadtest/results/2631053-9aa80e7.json` (`9aa80e7` is from before
the branch's history was tidied, and on no branch or tag; LOADTEST.md says what it held).

| `main` at `2631053` against tenancy, 2026-11-25 | `main` | tenancy | tenancy against `main` |
| --- | --- | --- | --- |
| Monitor list, requests/s, mean (lowest to highest) | 160.8 (156.8 to 163.1) | 151.7 (148.6 to 153.5) | 94.3%; each pair 91.4% to 97.3% |
| All requests, requests/s | 358.0 (349.2 to 366.3) | 337.3 (328.7 to 341.1) | 94.2% |
| Signed-in request inside Django, mean | 10.64 ms (list), 12.01 ms (uptime) | 11.43 ms, 12.73 ms | about 0.75 ms more |
| Cached status page inside Django | 1.45 ms | 1.45 ms | the same |

The difference is larger than the run-to-run spread, so it is a real cost and
not noise. It is the time inside Django: the workers' time per 100 requests of the
mix predicts 93.8% of `main`'s throughput, and 94.2% was measured. Both marks still
hold, 94% against the 90% mark and one statement more, so this decision stands.

Options for the number in this ADR: keep the first 97%, or replace it with this
measurement. Replaced: it is the one that can be repeated, and its runs show how
much the result varies. What it costs: the margin over the 90% mark is 4 points,
not 7, and the lowest pair was 91.4%.

**When to revisit:** if `make loadtest-compare` puts the monitor list under 90% of
`main`'s requests a second, or a signed-in request's extra time inside Django
goes past 1.5 ms, twice today's. The next measurement due is kept database connections
(`CONN_MAX_AGE`, the Performance task): one connection then serves many organizations, so the
`SET search_path` per request stays, while the cost of opening a connection goes.
Measure it with `make loadtest-compare BASE=<the commit before> HEAD=<the commit
with it>`.

## Amended 2026-11-27: schemas named after ids, the slug only a name

Decided in [ADR 0033](0033-organization-identity-and-slug-lifecycle.md), which
supersedes this ADR on the slug:

- **The slug** still never changes and is still checked before any SQL, but it no
  longer names the schema. A schema is `org_` and the organization's integer id
  (`org_17`), held by the check constraint `ck_organization_schema_name_is_id`;
  signup takes the id from the sequence before it inserts the row. A schema-name
  clash is a 500, logged at ERROR: it means ids and schemas disagree, not that the
  slug is taken. A taken slug is still a 409, answered before the clone lock.
- **Middleware, item 4**: the process now keeps, per slug, the organization's
  public id, slug, schema name (which holds its id) and URLconf, read through `orgs.lookup.routable`, for at
  most 300 s (`SLUG_CACHE_SECONDS`). The reason given for not caching the id ("a
  slug freed by a deletion must not let its old members in") is answered another
  way: access is decided by the caller's membership, found by schema name, and a
  schema name is never given to another organization; the ids next to it add no
  access path, and an entry is never older than 300 s.
- **Tasks and loops** name a failing organization `acme (<public id>)`, and log
  lines carry the public id and the slug (ADR 0017).
- **`migrate_all`** prints each organization's schema with its slug and public id,
  and names all three when one fails.

**When to revisit:** as in ADR 0033.

## Amended 2026-12-02: teams in each organization's schema ([ADR 0034](0034-teams.md))

Accepted 2026-12-02 as planned, built by "Teams and the monitors they own"
(ADR 0034 chose the organization's schema for teams over `public`):

- **A second tenant app, `teams`** (`TENANT_APPS = ["monitors", "teams"]`): `teams`
  and `team_members` in every organization's schema and in the template.
  `check_template` counts its migrations as it counts those of `monitors`, so a
  template without them is not cloned. A new organization's schema has both tables
  and no row: sign-up, the clone and the template create no team, and the
  migration leaves every monitor with no team.
- **A second reference across schemas**: `team_members.membership_id`, a
  `public.memberships` id with no foreign key, like `monitors.contact_id` (the
  assignee, renamed by the same work). No API call stores one yet: adding people
  to teams ("Team leads and team members") will check it with
  `require_active_member` after the organization's row lock, and removing a
  person from the organization will delete their rows in the same transaction.
  (2026-12-03: built as `teams.services.add_team_member`, which names the person
  by email and finds them among the organization's active members after that
  lock, `members.active_member_with_email`; [ADR 0034](0034-teams.md).)
  `tests/conftest.py::team_member_problems` checks every organization, next to
  `contact_problems` (formerly `assignee_problems`). (2026-12-10: `monitors.contact_id`
  gains writers, `monitors.services.create_monitor` with a `contact_id` and
  `set_contact` by id or email; each checks the person with `require_active_member`
  or `active_member_with_email`, which both now read the organization from the
  schema the connection is in, as an API key, which has no membership, needs;
  [ADR 0035](0035-roles-in-two-scopes.md), amended 2026-12-10.)
- **A third reference across schemas (2026-12-10)**: `api_keys.created_by_id`, the
  `public.memberships` id of whoever created the key ([ADR 0039](0039-limits-as-data-and-api-keys.md)),
  `DO_NOTHING` with no database constraint, like the two above. Only
  `apikeys.services.create_key` writes it, with the caller's membership read again
  after the organization's row lock. Unlike the two above it may name a
  membership that has ended: a key outlives its creator, so the list reads it with
  a LEFT JOIN and the column is nullable. `tests/conftest.py::api_key_creator_problems`
  checks that it is empty or a membership of the key's organization, active or
  not.
- **A foreign key inside a schema, made immediate by name.** `monitors.team_id`
  references `teams`; Django creates it `DEFERRABLE INITIALLY DEFERRED`, checked at
  the commit. `create_monitor` sets that one constraint `IMMEDIATE` by its name,
  `monitors.models.TEAM_FOREIGN_KEY`, so a team deleted after it was read fails the
  INSERT, which the service names (a 400 on `team_id`) instead of a 500 at the
  commit. Since 2026-12-03 `move_monitor` does the same for its UPDATE, and
  `delete_team` for its DELETE, which a monitor written into the team meanwhile
  fails as a 409 ([ADR 0034](0034-teams.md), its amendment of that date). The clone adds each foreign key under the template's name (no rename is
  needed, unlike UNIQUE constraints), and a test checks the name in the template and
  in a new organization.

Options for the last point: `SET CONSTRAINTS ALL IMMEDIATE`, simpler, but every
other deferred foreign key the transaction writes afterwards would be checked at
once too; the one constraint by name (chosen), at the cost of a constant that a
test keeps equal to Django's name; or nothing, leaving a 500 at the commit for a
race between creating a monitor and deleting its team.

**When to revisit:** when this query, run in an organization's schema (README,
_Database_, sets the search path), returns a row outside a test that no account
deleted from the shell explains (the query finds those too: ARCHITECTURE.md,
_Known limits_): a membership id stored by code that skipped its check. A database-level check, such as a trigger
on each table that stores one, is then worth its cost.

```sql
SELECT 'team_members' AS rows_of, membership_id FROM team_members t
WHERE NOT EXISTS (SELECT FROM public.memberships m JOIN public.organizations o ON o.id = m.organization_id
                  WHERE m.id = t.membership_id AND m.user_id IS NOT NULL AND o.schema_name = current_schema())
UNION ALL
SELECT 'monitors', contact_id FROM monitors c
WHERE contact_id IS NOT NULL AND NOT EXISTS (SELECT FROM public.memberships m JOIN public.organizations o ON o.id = m.organization_id
                  WHERE m.id = c.contact_id AND m.user_id IS NOT NULL AND o.schema_name = current_schema())
UNION ALL
SELECT 'api_keys', created_by_id FROM api_keys k
WHERE created_by_id IS NOT NULL AND NOT EXISTS (SELECT FROM public.memberships m JOIN public.organizations o ON o.id = m.organization_id
                  WHERE m.id = k.created_by_id AND o.schema_name = current_schema());
```

## Amended 2026-12-02: a preflight before any schema is migrated ([ADR 0036](0036-visibility-inside-an-organization.md))

Built by "No credentials in monitor URLs". **Migrations**, above, gains a step
before `public`: `migrate_all` asks every organization for the monitors a
migration of the code would refuse (`orgs/preflight.py`, the checks listed in
`migrate_all.PREFLIGHT_CHECKS`), names each by slug and id, and migrates nothing
while one is found; `migrate_all --preflight` runs that step alone, before the new
code starts. A refusal inside one schema's migration alone would leave the
organizations before it migrated under the new code. It costs 0.22 s per 200
organizations, 1 to 3% of a `migrate_all` with nothing to apply; the options, the
measurements and when to revisit are in ADR 0036's amendment.

## Amended 2026-12-10: a template ahead of the code is cloned ([ADR 0041](0041-releases-that-stay-compatible.md))

Rule 3, above, refused a template ahead of the code as well as one behind. Releases
now migrate first and roll the code after (ADR 0041), so during every release, and
after every rollback, the code that serves is one release behind the template: with
rule 3 as it was, every signup answered 503 until the code rolled, and after a
rollback until someone unapplied the template's newer migrations by hand.

| Option | Gives | Costs |
|---|---|---|
| Keep rule 3 | No change to the clone | Signups answer 503 through every release; a rollback is not just the previous image |
| **Refuse only a template behind; copy the template's migration records the clone lacks (chosen)** | Signups work during a release and after a rollback | One `INSERT ... SELECT` in the clone's transaction; relies on ADR 0041's rule that the newer schema works with this code |

Rule 3 now reads: **clone only a template that is not behind the code, at most one
release ahead of it, and never one being migrated or left half migrated.**
`check_template` refuses when a tenant migration on disk is not applied in the
template (the clone would record it without its tables), and when the template's
row in `public.schema_releases` is missing, `migrating`, or names this code's
release neither as its newest release nor as the one that newest release was
proven against (ADR 0041, "The template's window"). A template within that window is cloned; `orgs.template.copy_migration_records` then inserts into
the clone's `django_migrations` every record of the template it lacks, in the same
transaction and under the same locks, so the newer release's `migrate_all` applies
nothing to it. `NODATA` still copies no row of any other table. Safe because every
release's schema works with the previous release's code (ADR 0041, rule 1); a
migration that does not is a planned stop, with nothing running.

When to revisit: a rollback past one release (not supported by ADR 0041), or a
migration that a new organization must run rather than inherit (none exists: the
template holds no rows).

## Amended 2026-12-10: django-tenants 4.1.3 keeps constraint names

From 4.1.0 a clone keeps its source's unique constraint names. Cloning the template
under 4.1.3 left 0 constraints for `restore_constraint_names` to rename (6 under
4.0.6), so point 1's step now changes nothing.

| Option | Gives | Costs |
|---|---|---|
| Remove `restore_constraint_names` and its call | Less code on the signup path | A library regression is a 500 on every duplicate name in new organizations until a fix ships |
| **Keep it as a guard (chosen)** | A regression in a later release is repaired at signup, and the test below reports it | One catalog query per signup that renames nothing |

Point 1 now reads: the clone keeps the template's constraint names;
`restore_constraint_names` still runs after it and renames any it did not keep.
The guard would hide a regression from the catalog test, which signs up through
it, so `test_the_clone_itself_keeps_the_templates_names` in
`tests/orgs/test_schemas.py` signs up with the guard switched off and compares the
new schema's constraints and indexes with the template's. It fails under 4.0.6
(the six UNIQUE constraints get default names, `monitors_name_key` among them) and
passes under 4.1.3. Organizations created before 4.1.3 already carry the template's names,
because the step renamed them at signup.

When to revisit: that test fails after a django-tenants update (the guard is then
what keeps signups right: keep it, and report the regression upstream); or it has
passed through a few django-tenants releases and the guard's query shows in signup
time (remove the guard with its call in `orgs.template.clone_into`).

## Amended 2026-12-27: what creating an organization costs, measured again

A signup costs more than when _Measurements_ was written: the template has more
tables and django-tenants is newer (which of the two counts for how much was not
measured). Measured on django-tenants 4.1.3 and Postgres 16 with `compose.yaml`'s
settings, `pg_stat_statements` on, data on disk, 2 GB of memory; one machine with 16
threads that ran other work too (load 3 to 12), so the times are upper bounds more
than exact figures.

| Organizations | The service behind `POST /signup`, password hash included, a new connection each time: median (range, runs) |
| --- | --- |
| 30 | 0.51 s (0.47 to 0.60, 5) |
| 100 | 0.48 s (0.41 to 0.60, 5) |
| 300 | 0.81 s (0.71 to 0.99, 5) |
| 1,000 | 1.05 s (1.02 to 1.33, 5); 0.74 s at 1,023 with less other work (7 runs) |

- **What grows** is reading Postgres's catalog, which holds every schema's tables.
  At 1,000 organizations the largest reader is Django's list of tables, read 4 times
  while the clone's migrations are recorded: 266,000 of 823,000 buffers.
- **Signups a second**: one clone runs at a time, so about two at 100 organizations
  and one at 1,000. One that waits longer than `PULSE_SIGNUP_LOCK_TIMEOUT_MS` (2 s)
  answers 503.
- **Whom a clone blocks**: other clones and a migration of the template. It takes no
  lock stronger than a row write's on a table in `public`, and none on another
  organization's tables: with a clone's transaction still open, a second connection
  locked every table of another organization at once.
- **Many clones on one connection get slower and slower.** The library replaces its
  clone function at every clone, and the connection keeps the old one's plans, about
  390 and 11 MB in all each time: over 100 clones, from 0.69 to 2.12 s each. With the
  function created once: 0.62 to 0.70 s. The API opens a connection per request, so a
  signup never pays this. A loop that creates organizations closes its connection
  before each one, outside a transaction.
- **A database whose catalog was never analyzed**: 2.8 s at 300 organizations, 1.0 s
  after `ANALYZE`. Without statistics the planner looks each table's name up in every
  schema. Autovacuum collects them, and a restore runs `ANALYZE` itself.
- **`migrate_all` with nothing to apply**: 44 s at 413 organizations, 144 s at 1,023,
  one run each.

Nothing changes in how schemas are made: a second on a rare action is accepted. Not
built: recording a clone's migrations only by copying the template's records, which
would save the 0.09 to 0.14 s the library's own recording takes.

When to revisit: a signup takes more than 2 s (the `POST /signup` request's time), the
longest the next one waits; signups answer 503 because others are being created; or
`migrate_all` nears the 10 minutes of [ADR 0041](0041-releases-that-stay-compatible.md)'s
_When to revisit_.
