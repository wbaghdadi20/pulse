# 61. Deleted organizations

- Status: accepted, built in three parts. Part 1 built 2026-12-15 (what a deleted
  organization keeps, and the work that stops). Part 2 built 2026-12-15 (every
  request answers as an unknown slug). Part 3 built 2026-12-17 (deleting and
  restoring through the API). Amended 2026-12-25: the grace period is 30 days.
  The ticket's product rules (a deletion is soft and restorable by the owner for a
  grace period, then purged; memberships are kept; "active" is never cached; the
  database clock decides) were accepted by the owner with the phase 2 plan on
  2026-12-10; the engineering choices are this ADR's.
- Builds on: [ADR 0026](0026-schema-per-tenant.md) (one schema per organization),
  [ADR 0033](0033-organization-identity-and-slug-lifecycle.md) (lookups, the slug
  cache never decides "active"), [ADR 0041](0041-releases-that-stay-compatible.md)
  (expand, then contract), [ADR 0048](0048-soft-deleted-monitors.md) (soft
  deletion, the one grace period `PULSE_GRACE_DAYS`).
- The purge after the grace period is ticket 48's, built 2026-12-17
  ([ADR 0059](0059-purge.md), Part 4).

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
A dump holds only the accounts of the organization's members, and the account
that deleted it may no longer be one (it left since):
when neither the dump nor the database holds it, `restore-tenant` empties the
column, as deleting that account would have, instead of failing at the commit.
The deletion itself checks the constraint at its own statement
(`check_at_each_statement`): an account deleted between the role's check and the
write is a 403, not a 500 at the commit.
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
- `orgs.releases.purged_organizations()` is the one rule for "purged" until 48
  adds its own column: the grace period over (`purge_after <= now()`) and the
  schema gone. A deleted organization still within its grace period whose schema
  is gone is a fault, as for an active one: `migrate_all` stops naming it and
  `make releases` fails on it, since its owner may still restore it. 48 keeps the
  callers (migrate_all, `make releases`) agreeing when it changes the rule.
- `orgs.services.delete_organization(caller, *, factor, reason)` and
  `restore_organization(user, slug, *, factor, recent_password)` (Part 3). Ticket
  46 calls the first with `reason=DeleteReason.LAST_MEMBER_LEFT`, inside its own
  transaction once it holds the organization's lock (the second lock in one
  transaction is granted at once). Restore answers 404 once `purge_after` has
  passed, whether or not 48 ran.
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

## Part 3: deleting and restoring through the API

### Context

The ticket: the owner deletes the organization (`DELETE /t/<slug>/`, 202, with a
recent password); its owner restores it within the grace period (`POST
/me/organizations/<slug>/restore`, 200); anyone else, and once `purge_after` has
passed, gets 404. Unsent alerts from before the deletion are never sent after a
restore. Parts 1 and 2 made the state, stopped the work and made every request
answer 404; this part adds the two routes.

### Options

#### Who may restore, and how a refusal answers

- **(a) The delete action, `DELETE_ORGANIZATION`, judged on the caller's
  membership there; anyone it does not allow gets the unknown slug's 404**, as
  ADR 0048 restores a monitor with `DELETE_MONITOR`. Chosen: one row of the role
  table for one group of people.
- (b) A `RESTORE_ORGANIZATION` action: a second row and a second key rule for the
  same people.

`DELETE_ORGANIZATION` is the owner's only, never a key's (`KEY_NEVER`: a key has
no password to confirm), asks for the owner's proven second factor
(`MFA_ACTIONS`), and its route is sensitive (`RecentPassword`). An owner whose
account cannot log in any more cannot restore it, and nobody else can. Whether
acksession's operator should be able to (an operator command, recorded in the
operator log, about half a day) is an open product question; until it is
decided, only the owner restores, as the ticket says.

> Since 2026-12-26 the operator restores it too, with `make restore-organization` (amendment of
> that day).

#### The order of a restore's answers

- **(a) In the service, after the lookup and the role: 404, then the second
  factor's 403, then `reauth_required`.** As `RecentPassword` says for a need known
  only after a lookup. Chosen: a stale session probing slugs learns nothing; only
  the owner hears that a password or a code is missing.
- (b) `RecentPassword` as a permission: a 403 before the 404 for every slug, which
  tells a stale session nothing either, but breaks the house order (404 first).

The deletion keeps the house order through its permissions (the role's 403, the
factor's, then `reauth_required`); under the organization's lock it answers 404
when the organization is already deleted (a second request racing the first),
then reads the caller's role again.

#### What a restore ends

- (a) The ticket's words: deliveries created before the deletion, still unsent.
- **(b) Every delivery still waiting when it is restored: pending, and sending
  whose lease has passed** (its worker died; its open attempt ends `lease_lost`, as
  a takeover writes it), each `skipped` with `organization_was_deleted` and kept
  in the delivery log. Chosen: it also ends what a check in flight at the
  deletion made after its commit, and a retry queued before it. Nothing made
  before or during a deletion is current after it.

A sending delivery whose lease still holds (deletion and restore within one
attempt's time limit) finishes and is recorded. Alerts have no state of their own
since ADR 0054: what they send is their notification's deliveries, which (b)
ends. Lock order: the organization row, then (in its schema) the delivery rows in
id order, `FOR NO KEY UPDATE`, without the destination's row or the claim lock: a
claim waits on the delivery row and finds it ended; a destination change locks
its deliveries in id order too, so no cycle.

#### Where the record goes

- **(a) An audit entry in the organization's schema (`organization.deleted`,
  `organization.restored`, the columns before and after, and a restore's count of
  the deliveries it skipped, each of which says so itself) and an operator event in
  public (actor `api`; the reason, the times and account ids, never an email).**
  Chosen: the organization's own history comes back with it, and the operator
  log outlives the purge, as sign-up's `organization.created` does.
- (b) The audit log only: gone with the purge.
- (c) The operator log only: not in the organization's history.

The action `restore-tenant` writes, `organization.restored_from_dump`, keeps its
value; its Python name becomes `ORGANIZATION_RESTORED_FROM_DUMP`, so
`ORGANIZATION_RESTORED` is this restore's.

#### A status page read while it is restored

A status miss reads the row first (Part 2). One that read it just before a
restore committed adds its marker after the restore's commit dropped every key.

- (a) Keep that marker 300 s, as the deletion's: the restored page stays 404 for
  up to five minutes while its API answers.
- **(b) A miss keeps its marker for `PULSE_STATUS_CACHE_SECONDS`**, the time a
  stale page is already served; the deletion's own marker still lasts 300 s, so a
  rebuild straddling the deletion never replaces it. Chosen: the same window as
  any other change to the page. Costs: once the deletion's marker has expired, a
  deleted organization's status page costs one read per
  `PULSE_STATUS_CACHE_SECONDS` instead of per 300 s.

#### The deletion's answer

202 with `organization_id`, `slug`, `name`, `deleted_at` and `purge_after`, as
the ticket says: the organization is marked deleted at once and its purge comes
later, and the body says until when the owner may restore it. No body is read
from either request.

### Decision

- `orgs.policy`: `DELETE_ORGANIZATION`, the owner's, in `KEY_NEVER` and
  `MFA_ACTIONS`.
- `orgs.services.delete_organization` and `restore_organization`, one
  transaction each, the organization's row locked first; the views
  `OrganizationView.delete` and `RestoreOrganizationView`.
- `notifications.deliveries.skip_left_by_deletion()`, in the restore.
- `monitors.status_page`: the deletion's commit leaves the marker; the restore's
  drops both keys (`invalidate()`, in the organization's schema); a miss's
  marker lasts `PULSE_STATUS_CACHE_SECONDS`.
- `restore-tenant` empties `deleted_by_id` when it names an account neither the
  dump nor the database holds; "purged" needs the grace period over.

## Known limits

- While a release rolls, and after a rollback to a release before this one, the
  previous release's processes do not know the columns: they serve, check and
  alert for deleted organizations until this release serves alone (README,
  _Releases_). Do not delete organizations during a roll.
- Through the API only the owner restores. The operator restores one whose owner
  cannot (amended 2026-12-26, below).
- A delivery attempt in flight at the deletion finishes and is recorded; one
  still in flight at the restore (both within one attempt's time limit) is left,
  and a retry it schedules may be sent after the restore. An alert the previous
  release made, whose `send_alert` message arrives only after the restore, is
  handed to the destinations (that path goes with the alerts' old columns in the
  next release).
- Failures checked before the deletion still count toward an incident after the
  restore (a monitor restore resets its window, ADR 0048; an organization's does
  not), and an incident open at the deletion stays open until checks resolve it.
- The days an organization was deleted show as not observed in its daily figures.
  Since 2026-12-25 its restore makes them a gap in each monitor's interval history
  (`monitors.intervals.resume`), so figures that read it can leave them out
  ([ADR 0065](0065-reports-by-time.md)).
- A deleted organization holds its slug through its purge and the hold after it
  (ADR 0059, Part 4).
- A status request that read the row just before a restore committed keeps the
  restored page at 404 for up to `PULSE_STATUS_CACHE_SECONDS`.
- If Redis fails at the restore's commit, the deletion's marker stays: the
  restored status page answers 404 until it expires (300 s).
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

- Organizations deleted and restored often enough that a restored incident's
  failure window matters: reset it at the restore, as ADR 0048 does for a monitor.

- A task that must run in a deleted organization: an exemption in
  `OrganizationTask`, with its reason.
- django-tenants migrating one schema per call differently (its `--schema` path
  creating objects in public, or no longer checking that the schema exists):
  `migrate_organization`'s test fails first.
- A new path that answers under `/t/<slug>/` before the membership is read with a
  status other than 401, 405 or 429: it joins `BEFORE_THE_ORGANIZATION`, or
  `tests/orgs/test_deleted_organization_requests.py` fails on it once added there.
- Status pages kept longer than 300 s: the marker must be kept as long.

## Amended 2026-12-17: the purge (ADR 0059, Part 4)

What "What ticket 48 builds on" expected, as built: the due list is
`restorable()`'s complement, on the same clock (`clock_timestamp()`), with the row
taken `FOR UPDATE SKIP LOCKED`, so a restore holding the row makes the purge leave
it to the next run and a restore that waited finds it gone (404). `migrate_all`
wraps `migrate_organization` in an advisory lock per organization and reads
`purged_organizations()` under it. `OrganizationTask` and the tenant middleware
stop a task or a request whose schema is dropped under it (a WARNING, the unknown
slug's 404 for a request, no retry for a task); everything that starts after the
purge stops on this ADR's checks, as for any deleted organization.

## Amended 2026-12-25: a grace period of 30 days

`PULSE_GRACE_DAYS` is 30 by default, 7 before; the options and the choice are in
[ADR 0048](0048-soft-deleted-monitors.md), amended the same day. An organization
deleted before keeps the `purge_after` its deletion was answered with.

What a longer grace period changes here:

- **Raw checks outlive `PULSE_RAW_CHECK_DAYS` in a deleted organization.** The hourly
  roll-up does not run in it (Part 1), so they stay until its restore or its purge:
  at the defaults, up to about 37 days old. The first hourly run after a restore sums
  them up, then deletes the old ones. Running the roll-up in deleted organizations
  was the alternative: it frees the space sooner, and costs an exemption to "nothing
  of it runs".
- **The slug is taken longer**: the 30 days, then `PULSE_SLUG_REUSE_DAYS` (90) after
  the purge.
- **Its data leaves later**: its schema the night after `purge_after` at the earliest,
  and the backups as their own retention lets it go.

When to revisit: the raw checks of deleted organizations take a noticeable share of
the database (compare the schemas' sizes): run the roll-up in them too.

## Amended 2026-12-26: the operator's restore

Part 3 left the restore to the owner alone and an operator's as an open question. An
owner who left the customer, or lost their account, then loses the organization at
`purge_after`. acksession runs the installation and needs a recorded way to restore it
before that, without giving any role of Pulse power over other organizations.

### Options

**How it reaches the restore**

- **(a) One private core, two entry points.** `orgs.services._bring_back` holds
  everything a restore does once someone decided who may: the columns cleared, the
  interval history resumed, the waiting deliveries skipped, the audit entry, the status
  page dropped. The owner's route and the operator's command each authorize in their
  own way and call it. Chosen: the same effects by construction, and the owner's tests
  guard both.
- (b) The command calls the owner's restore as the owner: forges the owner's
  authorization and the audit entry's actor.
- (c) A second implementation: the same steps twice, and they drift.

**Which deletion it undoes**

- (a) Whichever stands when it runs. A command found in a shell's history, run again
  after the owner restored the organization and deleted it on purpose, undoes the
  second deletion.
- **(b) The one named by its `deleted_at`**, which the plan prints in full
  (microseconds, UTC) and a confirmed run must give back; compared under the row lock.
  Chosen. No new column: `deleted_at` is read from the database's clock once per
  deletion. Costs: a second value to copy.
- (c) An id per deletion: as (b), with a migration, for a difference no clock shows.

**Who may run it**

- **(a) Whoever can run commands in the `api` container.** Chosen, as for every
  operator command (ADRs 0044, 0049, 0056). An operator is not a member, so no role,
  second factor or recent password applies, and `orgs.policy` is unchanged. The command
  prompts for nothing, checks its arguments before it reads anything, and exits 1 on
  every refusal except `not_deleted`, so a wrapper can restrict and log it.
- (b) A role or a route for operators: power over every organization inside the
  application, one stolen session away.

**What a refusal leaves**

- **(a) An operator event for each confirmed run, `organization.restore_refused` with
  its outcome when nothing changed.** Chosen: "why was it not restored in time" is asked
  after the terminal that ran it is closed. Written in a transaction of its own, after the
  refused one rolled back. An error nobody expected (a deadlock, a missing table) is
  recorded too, as `failed` with its class, and still raised: the operator sees all of
  it. Not recorded there: a run killed, or a database that cannot be reached: the
  second is one line on the terminal that ran it, in no log. A plan writes nothing.
- (b) The operator's terminal only, as the other commands' refusals.

**Matching a run to who ran it.** Pulse cannot verify the name or the login it is given.
A run id, the caller's own (`OPERATION_ID=`) or a new one, is kept as the request id of
the operator event, the audit entry and the log lines, so acksession's record of who
logged in to the host can be matched to Pulse's. The alternative, matching by time, is
ambiguous when two people work at once.

**An organization with no owner with an account** is refused: restored, nobody could run
it. Giving it an owner decides who controls a customer's data, which needs its own way
of checking who asks. **No mail** goes to the owner: whoever took the request answers
it, and the organization's audit log shows the restore.

### Decision

- `make restore-organization ORG_ID= REASON= [OPERATOR=] [OPERATION_ID=]` prints a plan;
  with `DELETED_AT= CONFIRM=yes` it restores (`orgs.services.plan_operator_restore`,
  `restore_by_operator`).
- Under the organization's row lock and on the database's clock it refuses, in this
  order: `unknown`, `not_deleted` (exit 0: run twice, it is safe), `purged`,
  `other_deletion`, `grace_over`, `schema_missing`, `no_owner`. A lock not granted within
  `PULSE_SIGNUP_LOCK_TIMEOUT_MS` is `busy`; the purge or a migration holds it.
- The audit entry is by `system` with `restored_by` `operator`: members read it, so the
  operator's name stays in the operator log.
- Every limit of Part 3 on what a restore brings back applies.

### How much one restore does, and its numbers

One transaction, 20 to 23 SQL statements: more when deliveries wait or a sending one's
lease ran out, never more for more rows. The rows they write
grow with its live monitors (each interval history resumed) and the deliveries still
waiting (each marked skipped). It cannot be split: between two parts the organization
would run with deliveries from before its deletion still waiting to be sent.

| Live monitors | Waiting deliveries | Time |
| --- | --- | --- |
| 0 | 1 | 35 ms |
| 100 | 101 | 29 ms |
| 1,000 | 1,001 | 129 ms |
| 10,000 | 10,001 | 997 ms |

Measured 2026-12-26, one run each, Postgres 16 in Docker on a 16-core development host
that other work shared: the shape is the evidence, not the milliseconds. Only this
organization's row and rows are locked, so no other organization waits.

- **A lock wait of `PULSE_SIGNUP_LOCK_TIMEOUT_MS`, 2 s by default**: the setting signup
  and the other operator commands use, not a new one. What holds the row in normal use is
  a change to the organization's people, its deletion or another restore. The longest
  measured, the restore above, is half of it. An assumption for larger ones: check it by
  counting `organization.restore_refused` events with the outcome `busy`; a second run is
  safe.
- **A run id of 1 to 64 characters**: the width of `request_id` in `operator_events` and
  `audit_events`. A UUID, what the command makes when none is given, is 36.

### Known limits

- The command is a tool, not a security boundary: whoever has the host's shell, Docker
  or the database holds every organization already.
- The name, the login and the run id are recorded as given.
- A restore does not move ownership. An owner who can no longer log in still owns the
  organization: its admins and members work, and nobody can delete or transfer it.
- **An owner who left the customer but can still log in gets every owner right back**:
  they can delete it again, or hand it to someone else. No command takes ownership from
  them. The runbook has the operator ask before restoring, and have them transfer it
  right after when they agree; that leaves them an admin, whom the new owner
  removes (ADR 0014, amended 2026-12-26).
- An operator cannot undo a restore: only its owner deletes it again.
- An organization with no owner with an account is purged at its `purge_after`. A
  deactivated account counts as none: `make deactivate-user` closes the account of a
  deleted organization's owner, and that organization is then past restoring
  (ADR 0014, amended 2026-12-26).

### When to revisit

- Customers whose owner is gone need ownership moved, a restored organization is deleted
  again by an owner who left, or an organization without an owner
  is asked for: an operator's transfer of ownership, with how the request is verified.
- acksession runs the command through a wrapper that knows who logged in: record that
  identity beside the name given, saying where it came from.
- An organization comes near 10,000 live monitors, or a restore is refused as `busy` with
  no purge or migration running: measure it again on the production host.
- Customers expect a mail about a restore: send it from a task, through `core.mail.send`.
