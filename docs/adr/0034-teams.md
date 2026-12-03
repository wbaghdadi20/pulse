# 34. Teams inside an organization; a monitor in at most one, and its contact

- Status: accepted, 2026-12-02. Decided by the owner. Built in part, amended 2026-12-02 ("Teams and
  the monitors they own": the tables, a monitor's team and contact, reading
  teams); "Team leads and team members" builds the rest and records it there. Question Q3 of the design (must a monitor
  belong to a team?) was first answered on 2026-12-02 with "exactly one, and
  'General' first"; a review of the open choices the same day changed it to an
  optional team, which is the decision below, with the first answer kept as an
  option and the reasons it was set aside. The `assignee` renamed `contact`
  (question Q8) was decided the same day. How it is built, below, is
  engineering that follows them.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 3.2 to 3.9. Roles inside teams: [ADR 0035](0035-roles-in-two-scopes.md).
  Who sees a team's monitors: [ADR 0036](0036-visibility-inside-an-organization.md).

## Context

An organization is the wall: one Postgres schema each ([ADR 0026](0026-schema-per-tenant.md)),
and a request under `/t/<slug>/` reaches nothing of another. Inside one, nothing
groups monitors. A monitor has an optional assignee, a `public.memberships` id
kept valid by the services, and that assignee is also who may reach it
([ADR 0014](0014-ownership.md)). Nothing says which group of people owns a
monitor or should hear about its incidents. The assignee is a model field only:
it is in no serializer and not in `docs/openapi.yaml`, so no client has seen it.

Decided by the project owner and the mentor on 2026-12-01, as requirements:

- Teams are added now: "Teams inside one organization differ in reliability
  targets and in the kinds of services they run, not just in ownership."
- A person can be in several teams of one organization, and in several
  organizations.
- Per-team reliability targets are a later goal that the model must make easy.

Example: Acme has 12 monitors. Nine check its clients' ERP systems; the website
and single sign-on serve everyone. Erin's team runs the ERP, Dan's the payroll
service; Dan also helps on the ERP, and he is a member of Globex as well.

## Options

Where the team tables live:

| Option | Gives | Costs |
| --- | --- | --- |
| `teams` and `team_members` in `public`, with `organization_id` | real foreign keys from team memberships to memberships; removing a person cleans their team rows without entering a schema | shared tables with an organization filter again: one forgotten filter shows Globex the names of Acme's teams, which one schema per organization exists to prevent. `monitors.team_id` would cross schemas without a foreign key, on the most used relation. Team settings (a latency default, later targets) would sit in `public`, away from the monitors they govern. Each new `public` table is a special case in a per-organization restore (PR #52) |
| **Both in each organization's schema, a tenant app `teams`** (chosen) | a forgotten filter cannot leak a team; `monitors.team_id` is a real foreign key, so Postgres refuses a monitor in a team that does not exist; teams travel with the organization in backups and restores | `team_members.membership_id` crosses schemas without a foreign key, like `monitors.assignee_id` today: kept by the services, checked by a test |

A monitor's team (question Q3):

| Option | Gives | Costs |
| --- | --- | --- |
| **Optional: no team means the organization's; only the owner and admins change such a monitor; four guardrails** (chosen, 2026-12-02, after the review) | one migration (a nullable column and its index), no backfill; no "General" in sign-up, the seeds or the test fixtures, and no team row for the owner to keep in step; shared things (the website, single sign-on) are honestly the organization's | a `team: null` row in reports and filters; monitors can pile up at organization level; a team member on call cannot touch an organization-level monitor |
| Required, and every organization starts with "General", for shared monitors, led by an admin (the answer first recorded on 2026-12-02) | a team on every monitor, guaranteed by the database; one path for permissions, routing and team defaults | three migrations (the deferred foreign key blocks `SET NOT NULL` in the transaction of the backfill); "General" created by sign-up, the migration, the seeds and the fixtures, with the owner as its first lead; "General" can become a catch-all that looks like a real team in every report |
| Required, and no team made for you | every monitor owned | no monitor can be created before a team exists; existing monitors still need one |
| A monitor in several teams (a link table) | a shared dependency, such as single sign-on, belongs to every team that relies on it | whose lead decides, whose latency default applies and whose alert routes fire become rules of their own; a per-team target counts the monitor once per team, so teams' figures no longer add up |

The person to ask about a monitor (question Q8):

| Option | Gives | Costs |
| --- | --- | --- |
| **Rename `assignee` to `contact`, any active member, granting nothing** (chosen) | says what it is, the person to ask; Datadog's catalog keeps the same split, a team that owns apart from contacts; free now, since the field has never been in the API | a column rename and the tickets' words; Grafana's "contact points" are destinations, a small risk of confusion |
| Keep `assignee` | nothing to rename | suggests work and rights it no longer gives, and takes the word PagerDuty and Jira use for "who is handling this incident", which Pulse will want for acknowledging |
| `owner` | familiar | clashes with the `owner` role and with "the team owns the monitor" |
| Drop it: the team is the only owner | one idea of ownership | rewrites agreed tickets (personal routes for "my monitors", the routes' filter, clearing on removal) for no gain now |
| Keep it, only a member of the monitor's team | tidier | leaving a team must clear that person from the team's monitors, and moving a monitor must clear or refuse: more locks and tests for little gain |

What sits under a team:

| Option | Gives | Costs |
| --- | --- | --- |
| **Teams now; services, environments and labels later** (chosen) | the scope of the decision, nothing built that nobody has asked for | a team with many monitors has no grouping below it until services come |
| Teams and services now | the unit a reliability target and a report for non-technical readers would attach to | a second set of endpoints, permissions and tests, and a service state rolled up from monitors, for no request yet |
| Teams, services, environments and labels now | the whole model at once | about twice the work, before any of it is used |

## Decision

Engineering choices:

- **A tenant app `teams`** (`TENANT_APPS = ["monitors", "teams"]`), in each
  organization's schema and the template:
  - `teams`: `name` (100 characters, trimmed and not empty,
    `ck_team_name_trimmed`), unique ignoring case (`uq_team_name`, a unique
    index on `lower(name)`; being an index, a clone keeps its name);
    `created_at`. [ADR 0038](0038-slow-responses-and-status-codes.md) adds
    `degraded_latency_ms`.
  - `team_members`: `team_id` (foreign key, `on_delete=DB_CASCADE`: deleting a
    team ends its memberships in Postgres), `membership_id` (a
    `public.memberships` id with no foreign key, the pattern of the monitor's
    contact), `role` (`lead` or `member`, ADR 0035), `created_at`;
    `uq_team_member` on `(team_id, membership_id)`; an index on
    `membership_id`.
- **Services, environments and labels come later**, without moving data: a
  `services` table under a team and a nullable `monitors.service_id`, with a
  composite foreign key `(service_id, team_id)` so a monitor's service is always
  of its own team; an environment column; a `monitor_labels` table, starting
  from the planned "Tags" work.
- **Rules across schemas**: `team_members.membership_id` and
  `monitors.contact_id` are active members of the organization.
  `teams.services.add_team_member` checks it after taking the organization's
  row lock; removal, leaving and deactivation delete the person's
  `team_members` rows and clear them as contact in the same transaction;
  `team_member_problems()` and `contact_problems()` (today
  `assignee_problems()`, `tests/conftest.py`) run after every lifecycle test.

Why the organization's schema: a list of teams that forgets its organization
filter cannot show Globex the names of Acme's teams, because Acme's teams are not
in Globex's schema; and a monitor's team is a real foreign key, so Postgres
itself refuses a team that does not exist. The cost, a second reference across
schemas, is the one the monitor's contact already has, kept the same way.

Decided by the project owner on 2026-12-02 (Q3, after the review of open
choices; Q8):

- **A monitor belongs to at most one team.** No team means it is the
  organization's: an organization-level monitor. Nobody gets a "General" team;
  the migration leaves every existing monitor at organization level, and admins
  create teams and move monitors into them.
- **Only the owner and admins create, change, move, publish or delete an
  organization-level monitor**; every member reads it, as every monitor (ADR
  0035, ADR 0036). Its alerts use the organization's default destinations and
  routes; its slow-response threshold is its own, since it has no team default
  to fall back to (ADR 0038). There is no organization-wide latency default yet:
  it stays deferred. The owner's wording, "thresholds fall back to organization
  defaults", is read as "to the organization's default once it exists"; the
  incident thresholds N and M are already the same for every monitor (design,
  Q3).
- **Four guardrails:**
  1. `team_id` must be sent when a monitor is created; `null` is allowed and
     means organization level. A script has to say where its monitor goes, so a
     script that works with one team keeps working with five.
  2. Only the owner and admins change organization-level monitors (above).
  3. A team that still has monitors cannot be deleted (409, `PROTECT`):
     deleting a team never moves its monitors to organization level silently.
     From "API keys for scripts" on, the same holds for a team that has keys
     that are neither revoked nor expired ([ADR 0039](0039-limits-as-data-and-api-keys.md)).
  4. The leftovers stay visible: `GET /t/<slug>/monitors/?team=none` lists the
     organization-level monitors, and the organization summary counts them.
- **`assignee` is renamed `contact`**: the optional person to ask about the
  monitor, any active member of the organization, granting nothing.
  `monitors.contact_id`, `contact: {"id", "email"} | null` in answers, the
  creator by default; a monitor created with an API key has none unless its
  body names one.

Engineering, following Q3 and Q8 (the decisions do not spell them out;
confirmed by the owner on 2026-12-02):

- **`monitors.team_id`**, null, a foreign key with `on_delete=PROTECT` and an
  index (Postgres indexes nulls, so `team_id IS NULL` uses it). Django creates
  its foreign keys `DEFERRABLE INITIALLY DEFERRED`, checked at commit, so the
  services that write `team_id` or delete a team (`create_monitor`,
  `move_monitor`, `delete_team`) start their transaction with
  `SET CONSTRAINTS <that foreign key> IMMEDIATE`, naming the one constraint
  (`ALL` would also make every other deferred foreign key the transaction
  writes immediate), and a violation (SQLSTATE 23503, matched by that name)
  maps to 409 on a delete and to 400 on `team_id` on a create or move. The name
  is Django's, kept as a constant; a new organization's schema keeps it, since
  django-tenants' clone adds each foreign key under the template's name, which
  `tests/orgs/test_schemas.py` already checks for every constraint. Once soft-deleted
  monitors exist, those awaiting their purge count too. One migration: the
  tables, the nullable column and its index; no data step.
- **Moving a monitor** is its own call, `PUT /t/<slug>/monitors/<id>/team/`, by
  the owner and admins, with a team id or `null` (to organization level); its
  checks, hourly rows, incidents and alerts stay with it.
- **`contact` comes with teams**, in the same pull request: the column is
  renamed in place (no data change), and answers carry `contact` next to
  `team`, both loaded with the monitor in one query. Setting and clearing it is
  "Assign, release, transfer ownership".

Why, in plain words. The design's argument for a required team was that an
optional one gives "every feature keyed by team a second branch". Most of those
branches exist anyway, because a new team has no settings either: alert routing
falls back to the organization's default destination for a team with no routes,
and `require(...)` without a team already falls back to the organization's role
table, which allows the owner and admins and refuses members, the rule decided
here. What remains is a `team: null` row in reports and a `?team=none` filter.
And the two directions are not equally cheap: optional to required later is
"create 'Shared', move every monitor with no team into it, `SET NOT NULL`", and
the null branches become dead code; required to optional breaks every place
that assumes a monitor has a team. Example: after the migration Acme's 12
monitors are at organization level. Bob, an admin, creates ERP, makes Erin its
lead and moves the 9 client monitors in. The website and single sign-on stay at
organization level, changed by admins and alerting the organization's default
destination. `contact` because the field says who to ask, not who works on it:
Erin stays the contact of `erp-login` after it moves, and she has no right over
it that her role does not give.

## Consequences

- A monitor's team is a join, not a convention; a monitor with no team is
  visibly the organization's.
- Two cross-schema references (`monitors.contact_id`,
  `team_members.membership_id`), each kept by its writers and checked by a
  test, never by Postgres.
- The lock order of the people-changing services gains two steps: the
  organization's row, invites, memberships by id, then the team row and the
  team membership rows in the organization's schema. Adding someone to a team
  and removing them from the organization both take the organization's row
  first, so they never interleave.
- Sign-up, the seeds and the test fixtures create no team; the migration
  changes no row.
- A person who joins an organization is in no team until a lead or an admin adds
  them, and so cannot create monitors (ADR 0035; question Q6 of the design,
  decided 2026-12-02). In an organization with no team yet, only the owner and
  admins create monitors.
- Monitors can pile up at organization level, where only the owner and admins
  change them; the count in the summary and `?team=none` show it.
- Reports "by team" have one row more, `team: null`. Totals still add up: a
  monitor is in at most one team.
- A monitor moved to another team brings its past hours with it: a report per
  team over 90 days counts them for the new team. If that matters once targets
  exist, the roll-up writes `team_id` into each hourly row from then on.
- Per-team targets later are a table of objectives per team and sums over the
  hourly rows of its monitors (design, 3.9); organization-level monitors count
  in the organization's figure. The integers that make them up (`checks`,
  `failures`, and ADR 0038's `degraded`) add up across hours and monitors.
- Per-organization backups and restores carry teams with no change, since they
  are in the organization's schema.

## When to revisit

- **Monitors stay at organization level**: more than half of an organization's
  monitors have no team 30 days after its second team exists. To see it:
  `SELECT team_id IS NULL, count(*) FROM monitors GROUP BY 1` in each
  organization's schema, or the summary's count. Ask the organization to move
  them, or move them into a "Shared" team; if it keeps happening, make the team
  required with the backfill above.
- **Admins edit organization-level monitors for members more than once a
  week** (from the audit log, once it exists): move those monitors into a team,
  or a "Shared" team whose members may change them.
- **A team needs a grouping below it**: more than about 20 monitors in one team,
  or a report asked for "per system" or "per client". Build services (the path
  above). To see it: `SELECT team_id, count(*) FROM monitors GROUP BY team_id
  ORDER BY 2 DESC` in each organization's schema.
- **Two teams must not see each other** and a separate organization is too much:
  the per-team "members only" switch (ADR 0036).
- **People ask for one contact per team** instead of per monitor: route by team
  and drop `contact`, one column and the tickets that use it.
- **An organization with more than 50 teams**: a cap on teams joins the quotas
  per organization ([ADR 0039](0039-limits-as-data-and-api-keys.md)).
- **Where teams live**: only if [ADR 0026](0026-schema-per-tenant.md) is
  reopened; teams follow the monitors they own.
- **Teams are asked for reliability targets**: the objectives table, `team_id`
  on hourly rows, and a coarser grain kept longer than 91 days for quarters and
  years.

## Amended 2026-12-02: what "Teams and the monitors they own" built

**Built.**

- The tenant app `teams`, in every organization's schema and the template:
  `teams` (name unique ignoring case, `uq_team_name`, a unique index on
  `lower(name)`; `ck_team_name_trimmed`) and `team_members` (`team_id` with
  `ON DELETE CASCADE`, `membership_id` with no foreign key, `role` `lead` or
  `member`, `uq_team_member`, `ck_team_member_role`, an index on
  `membership_id`).
- `monitors.team_id`, nullable, `PROTECT`, indexed (`monitors_team_id_idx`); no
  team is the organization's own monitor. The migration, sign-up, `make seed` and
  the test fixtures create no team: every existing monitor is in none.
- `monitors.assignee_id` renamed `contact_id` in place, its index renamed with it
  to the name Django gives a `contact_id` index. Answers carry `contact`
  (`{"id", "email"}`) and `team` (`{"id", "name"}`), both from the monitor's own
  query.
- `team_id` required on `POST /t/<slug>/monitors/`, `null` allowed, ignored on a
  `PATCH`; `create_monitor` sets the team foreign key `IMMEDIATE` by its name,
  `monitors.models.TEAM_FOREIGN_KEY`, so a team deleted after it was read is a
  400 on `team_id`, not a 500 at the commit ([ADR 0026](0026-schema-per-tenant.md)).
- `?team=<id>` and `?team=none` on the monitor list; `GET /t/<slug>/teams/` and
  `GET /t/<slug>/teams/<id>/` for every member, every read of teams through
  `teams.services`.
- `team_member_problems()` next to `contact_problems()` (formerly
  `assignee_problems()`) in `tests/conftest.py`, and an SQL check an operator can
  run (ADR 0026, its amendment of this date).

**Measured.** Queries per request, the same for 1 and for 20 rows: the monitor
list 4, as before (the team and the contact are joins); with `?team=<id>` 5 (the
team is looked up first, so an id that is no team is a 400, not an empty page);
the team list 5; one team 5. A dump now holds 16 locks per organization, its 8
tables and their 8 sequences, where it held 12 ([ADR 0029](0029-backups.md),
amended).

**Where it differs from the decision above, and why.**

- Two migration files, `teams.0001` and `monitors.0016`, where the design says
  one: a Django migration belongs to one app. They ship together; nothing is
  backfilled.
- An unknown team id answers `{"detail": "Team 3 not found."}`, as an unknown
  monitor's does, where the design's table of errors gave `"Not found."`: every
  member reads every team, so naming the id tells nothing more.
- Who reaches a monitor does not change yet: a member still reads and changes the
  monitors whose contact they are, until "Roles and who may do what" builds
  [ADR 0036](0036-visibility-inside-an-organization.md). So `?team=none` counts
  the caller's own monitors in no team.
- An email is shown only for an active membership of this organization: `null`
  once the account is gone, and for another organization's membership, which a
  write that skips the services could store.
- `ck_team_name_trimmed` refuses leading or trailing whitespace as Postgres's
  `\s` sees it (a tab, a newline, an em space), not only spaces as `btrim` would:
  "ERP\t" could otherwise be a second ERP for any writer but the API. It lets a
  no-break space through, which Postgres does not count as whitespace; the API
  strips it, as it strips every other.
- `team_member_problems()` and `contact_problems()` run in the tests that write
  team rows and contacts, not after every test: no service writes or ends either
  yet. "Team leads and team members" and "Remove, leave, rejoin, deactivate"
  add the writers, and an automatic check after every test with them.

**The new columns, during a release.** The release order (README, _Running
one_) starts the new code before `migrate_all`. Until an organization's schema is
migrated, its monitor routes answer 500 and its scheduled checks fail, since both
read every column of `monitors`: `team_id` alone does that, as any new column
would. A check that fails then is lost, not retried (the claim has already moved
`next_check_at`), so monitoring of that organization pauses without a sign; the
status page and the claim are unaffected. The rename adds the other direction:
the older code cannot read a migrated schema, so migrating before starting the
new code would only move the window. Design 3.7 says step 1 needs no second
release, which holds for the data, not for the rename. Options: one release
(chosen: Pulse has no production data yet, and the window lasts as long as
`migrate_all`); two releases, expand and contract (add `contact_id` and write
both, then drop `assignee_id`), or keep the column name with
`db_column="assignee_id"` (the database then keeps the old word): either removes
the older code's side, and with migrations run before the new code starts, the
window too; the cost is a second migration and code that writes both columns for
a release, or the old name.

**Left for "Team leads and team members".** Restoring one organization whose row
is still in `public` brings back its team rows and contacts as dumped, those of
people removed since included ([ADR 0029](0029-backups.md)). Once removal deletes
a person's team rows, the restore should drop the rows of members removed since,
as it already keeps their memberships removed.

**When to revisit:** as above. And for this step: when "Roles and who may do what"
is built, every member reads every monitor, and `?team=none`'s `count` is the
organization's; when Pulse has production data, a rename like this one goes out
in two releases.
