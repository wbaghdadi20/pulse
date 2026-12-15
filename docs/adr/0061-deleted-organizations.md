# 61. Deleted organizations

- Status: accepted, built in parts. Part 1 built 2026-12-15 (what a deleted
  organization keeps, and the work that stops). Part 2 (every request answers as
  an unknown slug) and Part 3 (deleting and restoring through the API) follow.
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

### Known limits

- While a release rolls, and after a rollback to a release before this one, the
  previous release's processes do not know the columns: they serve, check and
  alert for deleted organizations until this release serves alone (README,
  _Releases_). Nothing deletes an organization yet in this part.

### When to revisit

- A task that must run in a deleted organization: an exemption in
  `OrganizationTask`, with its reason.
- django-tenants migrating one schema per call differently (its `--schema` path
  creating objects in public, or no longer checking that the schema exists):
  `migrate_organization`'s test fails first.
