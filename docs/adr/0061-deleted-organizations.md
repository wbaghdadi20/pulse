# 61. Deleted organizations

- Status: accepted, built in parts. Part 1 built 2026-12-15 (what a deleted
  organization keeps, and the work that stops). Part 2 built 2026-12-15 (every
  request answers as an unknown slug). Part 3 (deleting and restoring through the
  API) follows.
  The ticket's product rules (a deletion is soft and restorable by the owner for a
  grace period, then purged; memberships are kept; "active" is never cached; the
  database clock decides) were accepted by the owner with the phase 2 plan on
  2026-12-10; the engineering choices are this ADR's.
- Builds on: [ADR 0026](0026-schema-per-tenant.md) (one schema per organization),
  [ADR 0033](0033-organization-identity-and-slug-lifecycle.md) (lookups, the slug
  cache never decides "active"), [ADR 0041](0041-releases-that-stay-compatible.md)
  (expand, then contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft
  deletion, the one grace period `PULSE_GRACE_DAYS`).
- The purge after the grace period is ticket 48's (ADR 0059).

## Part 1: what a deleted organization keeps, and what stops

### Context

An owner cannot leave Pulse, and a deletion that kept nothing would make a
mistake final. A deleted organization keeps its row, its schema and everything in
it for `PULSE_GRACE_DAYS`; during that time nothing of it is served or run, and
its owner can restore it as it was. This part adds the state and stops the
work; no route sets it yet.

### Options

#### Where the state is kept

- (a) Four columns on `public.organizations`: `deleted_at`, `purge_after`,
  `deleted_by_id`, `delete_reason` (`deleted` or `last_member_left`). Chosen: the
  row every request and task already reads, so no lookup costs a query more.
- (b) A table of deletions. One more join on every read that must leave deleted
  organizations out.

Two checks hold the columns together: `ck_organization_deleted` (`deleted_at` and
`purge_after` both null or both set) and `ck_organization_delete_reason` (null, or
a known reason on a deleted row). The reason is not required on a deleted row:
the purge may clear it. `purge_after` is written once, at the deletion, from the
database clock: changing `PULSE_GRACE_DAYS` later never moves it (ADR 0048).

#### Who deleted it, when that account goes

The ticket asks for a foreign key to `users` that empties when the account is
deleted. Django cannot declare it on this model: memberships reference
organizations with Python's `CASCADE` and invites with the database's, and
Django refuses a model in such a chain whose own reference uses either kind
(check `fields.E323`).

- (a) A column without a constraint in Django (`DO_NOTHING`, `db_constraint=False`)
  and the constraint added by the migration in SQL:
  `fk_organization_deleted_by ... ON DELETE SET NULL`. Chosen: the database
  empties it whoever deletes the account, Django or SQL (`restore-tenant`'s undo
  deletes accounts in SQL).
- (b) Move every reference to organizations to the database's kind. Changes the
  constraints of `memberships`, unrelated to this ticket.
- (c) A plain id with no constraint, as across schemas. Keeps the id of an
  account that no longer exists.

The constraint is checked at commit (`DEFERRABLE INITIALLY DEFERRED`), as every
foreign key Django creates: `restore-tenant` inserts organizations before users,
so a restored deleted organization can name an account the same restore adds.
Its `SET NULL` still happens at the delete (Postgres never defers an action).
`makemigrations` does not see it; the migration tests assert it.

#### Which code leaves deleted organizations out

`Organization.objects.active()` leaves out every row with `deleted_at` set (a
purged one too); `any_state()` does not. `lookup.routable` and `lookup.serving`,
`services.active_tenants()` and so `orgs.tenancy.in_each_organization` (beat's
tick, the roll-up, the key cleanup) follow `active()`. `lookup.find` and
`slug_is_held` read any state: a deleted organization holds its slug until the
purge. The test checkers of rules across schemas (`owner_problems()`,
`contact_problems()`, `team_member_problems()`, `api_key_creator_problems()`)
read any state: the rules must hold when it is restored.

#### Which tasks stop

- (a) Every task of a deleted organization, where it starts:
  `orgs.worker.OrganizationTask` already reads the organization's row there (ADR
  0033), now with `deleted_at`, and returns with one INFO line
  `task_not_run_organization_deleted: <task>`, carrying the organization's public
  id and slug. No error, no retry. Whether its message was queued before the
  deletion or after, or it runs in place. Chosen: `run_check`, `send_alert`,
  `send_delivery`, `send_invite_mail` and any later task, at no query more.
- (b) Only `run_check` and `send_alert`, as the ticket names them (written before
  deliveries and invite mail existed).

A task that must run in a deleted organization would need an exemption; none
exists (the purge runs from public).

#### Migrating deleted organizations

The ticket keeps migrating deleted organizations, so a restore finds its schema
current. Ticket 48 drops a purged schema and keeps the row, and asks that a
missing schema not stop the run. django-tenants listed every row and migrated
each; for a missing schema it fails to create `django_migrations` (no schema is
selected to create in) and the run stops there, the organizations after it not
migrated.

- (a) `migrate_all` iterates `any_state()` itself, oldest first, one
  `migrate_schemas --schema` call each. A deleted organization whose schema does
  not exist is skipped with a WARNING `schema_missing_not_migrated` (public id and
  slug) and a line in the output, and the run goes on. An active one whose schema
  does not exist stops the run naming it, recorded `migrating` as any failure,
  before anything runs in it. The release check (`make releases`, and the check
  of skipped releases at the start of each run) uses the same rule,
  `orgs.releases.purged_organizations()`: it names such an organization and never
  counts it as unrecorded, since no run will record it again. Chosen: Pulse's own list, tested, and one step per
  organization that 48 can wrap in its lock.
- (b) A django-tenants executor that filters the list: the library's internal
  executor API.
- (c) No change: 48's rollback case stops every run at the purged schema.

### Decision

- `orgs.0013`: the four columns, `fk_organization_deleted_by`, and the two checks.
  Expand only: the previous release never reads or writes them, and its rows leave
  them null, which both checks accept. Its way back drops the columns, and every
  deleted organization becomes active: for development or a planned stop, never
  part of a rollback.
- `active()` leaves deleted organizations out; `restorable()` is a deleted one
  whose `purge_after` is after the database clock at the statement.
- Every task of a deleted organization stops where it starts.
- `migrate_all` migrates each organization by its own call and skips a deleted
  one whose schema is gone.

### What ticket 48 builds on

- The columns and both checks; 48 adds its own and may clear `deleted_by_id` and
  `delete_reason` on a purged row: both checks allow it.
- `active()` excludes a purged row too; `restorable()`'s complement among deleted
  rows is 48's due list (`purge_after <= now()`).
- `migrate_all`'s `migrate_organization(org)` is the step 48 wraps in its lock,
  and the list is where it leaves out purged rows.
- `orgs.releases.purged_organizations()` (deleted, schema gone) is the one rule
  for "purged" until 48 adds its own column; 48 keeps its callers (migrate_all,
  `make releases`) agreeing when it changes it.
- `OrganizationTask` stops a task of any row with `deleted_at` set; 48 covers a
  task that started before the schema was dropped.

## Part 2: every request answers as an unknown slug

### Context

The ticket: from the deletion's commit, every request under the organization's
slug answers 404, to everyone, with a token or without, as an unknown slug does.
"Active" is never cached (ADR 0033), but each API process keeps a slug's route
for up to 300 s, and the cached status page answers with no query at all. So the
process that served the organization a second ago still routes it, and has to
learn otherwise without a query on every request: ADR 0033 measured the slug
cache against none and kept it.

### Options

#### Where a request learns the organization is deleted

- **(a) In the reads each path already makes, plus one read where nothing is
  read.** A member's request: the membership join adds
  `organization__deleted_at__isnull=True`. An API key's: `serving()`, already read
  for each key request, is read before the key's row and raises
  `OrganizationGone` (a `NotFoundError`, message `Not found.`). The status page: below. A 401, 405 or 429 under `/t/<slug>/`:
  `core/exception_handler.py` reads `serving(schema)` and answers the unknown
  slug's 404 when it is None. Gives: a member's and a key's request cost no extra
  query, a cached status page still none; the slug cache stays. Costs: four
  places to hold, each with its test; a 401, 405 or 429 under a cached slug costs
  one indexed read by schema (the unknown slug's 404 already costs one).
- **(b) The middleware reads `deleted_at` on every request served from the slug
  cache.** Gives: one place. Costs: one query on every tenant request, and a
  cached status page is no longer free, against ADR 0033's measurement.
- **(c) No slug cache.** Same cost as (b), and ADR 0033's measurement chose the
  cache.

For the 401s: **(a1) the exception handler, after the fact**, one place for every
present and future path that answers before the membership is read (no token, a
bad token, a bad or unknown key, a recent-password refusal without a token, a
method the route lacks, a throttle). It reads only the request's schema, never
`request.user` or `request.auth`: after an error inside an authenticator DRF has
not set them, and reading them authenticates again. Or **(a2) at each source**:
four places, and a later authentication path can forget one. **Chosen: (a) with
(a1).**

Two answers come from Django's middleware before any view, so neither the join
nor the handler sees them: a refused CSRF token (`/status/live` is the one view
outside DRF) and the 301 to a path with its slash. Both are failure paths and get
the same rule: the CSRF failure view, and the tenant middleware on a 404 that the
slash would redirect (the path with its slash is a route), read the organization
once and answer the unknown slug's 404 when it is no longer served
(`lookup.no_longer_served`). The middleware then
matches the path against the URLs an unknown slug is matched against, so the
redirect does not happen.

#### The status page

- **(a) The deletion's commit deletes the cached page; a miss reads the
  organization first.** Costs: a rebuild that read the row just before the commit
  stores its page just after the delete, and every process serves it for up to
  `PULSE_STATUS_CACHE_SECONDS`: not "404 from the commit on".
- **(b) A marker.** The deletion's commit puts `organization_deleted` in place of
  this release's page for 300 s (`MAX_STATUS_CACHE_SECONDS`, the longest a page
  is kept) and deletes the previous release's page. A hit on the marker is 404
  with no query; a miss reads the organization row before any table of its
  schema (deleted: it adds the marker, 404). A page is stored with `cache.add`,
  so a rebuild never replaces the marker. The restore's commit drops it
  (`invalidate()`). Gives: no window; a hit stays 0 queries. Costs: about 15
  lines, `add` where `set` was (the same on a miss).
- **(c) Read the row on every hit.** One query per status request, against ADR
  0033.

**Chosen: (b).** `OPTIONS /status` (the preflight a browser caches for 600 s)
and `/status/live` ask the same question through `status_page.served_page()` and
`is_served()`, and a 404 there carries no CORS headers, as an unknown slug's.

#### An API key of a deleted organization

404, as everyone gets, over keeping its 401: the ticket says "to everyone, with
or without a token", and a 401 would tell a key's holder the organization still
exists. A wrong key's 401 and a key's 429 become the same 404 through the
handler; a usable key's `last_used_at` is not written.

#### Joining, and the caller's list

`GET /me/organizations` leaves a deleted organization out (the restore route of
Part 3 is how its owner reaches it). The roles a person holds still count a
deleted organization's: its memberships come back with its restore, so an owner
or admin of one keeps their second factor (`DELETE /me/mfa` answers 409
`mfa_required_for_role`, ADR 0056; `members.roles_held_by`). An invitation of a deleted organization is
the invalid-invitation 400, on accept and on sign-up alike: the same answer as
an invitation that never existed.

### Decision

- `orgs.members.active_membership` and `memberships_of` read only active
  organizations' memberships; `invites.claim` refuses a deleted organization's
  invitation.
- `apikeys.services.usable_key` raises `OrganizationGone` when the key's
  organization is not served.
- `core.exception_handler`: a 401, 405 or 429 under a slug whose organization is
  not served is the unknown slug's 404; so are a refused CSRF token
  (`core.views.csrf_failure`) and a 404 that the slash would redirect (the tenant
  middleware).
- `monitors.status_page`: the marker, `served_page()`, `is_served()`,
  `forget_for_deletion()` (Part 3 calls it), pages stored with `cache.add`.

## Known limits

- While a release rolls, and after a rollback to a release before this one, the
  previous release's processes do not know the columns: they serve, check and
  alert for deleted organizations until this release serves alone (README,
  _Releases_). Nothing deletes an organization yet in Parts 1 and 2.
- A request that passed its checks before the deletion's commit finishes, and
  what it wrote is kept.
- A 401, 405 or 429, a refused CSRF token, or a 404 the slash would redirect,
  under a cached slug, costs one indexed read of `organizations` by schema (a status
  answer from the marker still costs none); a wrong API key costs two, since the
  key path reads the organization before the key's row, so no table of a deleted
  organization is read.
- If Redis fails at the deletion's commit, the marker is not set: a page cached
  before the deletion is served until it expires (at most
  `PULSE_STATUS_CACHE_SECONDS`), and every other path still answers 404.

## When to revisit

- A task that must run in a deleted organization: an exemption in
  `OrganizationTask`, with its reason.
- django-tenants migrating one schema per call differently (its `--schema` path
  creating objects in public, or no longer checking that the schema exists):
  `migrate_organization`'s test fails first.
- A new path that answers under `/t/<slug>/` before the membership is read with a
  status other than 401, 405 or 429: it joins `BEFORE_THE_ORGANIZATION`, or
  `tests/orgs/test_deleted_organization_requests.py` fails on it once added there.
- Status pages kept longer than 300 s: the marker must be kept as long.
