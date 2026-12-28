# 34. Teams inside an organization; a monitor in at most one, and its contact

- Status: accepted, 2026-12-02. Decided by the owner. Built, amended 2026-12-02 ("Teams and
  the monitors they own": the tables, a monitor's team and contact, reading
  teams) and twice on 2026-12-03 ("Team leads and team members": creating,
  renaming and deleting teams, moving monitors; then a team's people, adding by
  email, the lock order and the caller's teams); a person's places in teams end with
  their membership since 2026-12-26 ([ADR 0014](0014-ownership.md)). Not built: the
  organization summary with its count of monitors in no team (`?team=none` lists them),
  alerts by team ([ADR 0054](0054-delivery-per-destination.md)), and services,
  environments and labels. Question Q3 of the design (must
  a monitor belong to a team?) was first answered on 2026-12-02 with "exactly one, and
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

> Alert routes and default destinations aren't built: every destination receives every
> alert of its organization ([ADR 0046](0046-destinations.md)).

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

## Amended 2026-12-03: creating, renaming and deleting teams, and moving monitors, built

The first part of "Team leads and team members" (slice P5 of the design, section
9.1). The people of a team (adding, changing, removing, leaving) are its second
part.

**Built.**

- `POST /t/<slug>/teams/` `{"name"}`, by the owner or an admin (`CREATE_TEAM`):
  201 with the team as `GET /t/<slug>/teams/<id>/` answers it. The name loses the
  whitespace around it (Python's `str.strip`), must then hold 1 to 100 characters
  (400), and is unique ignoring case (409 `A team named "erp" exists.`, from
  `uq_team_name`, the name as sent).
- `PATCH /t/<slug>/teams/<id>/` `{"name"?}`, by the team's lead, an admin or the
  owner (`CHANGE_TEAM` on that team): 200 with the team; the same rules on the
  name; an empty body changes nothing, after the role is checked.
- `DELETE /t/<slug>/teams/<id>/`, by the owner or an admin (`DELETE_TEAM`): 204;
  Postgres deletes the team's `team_members` rows with it (`ON DELETE CASCADE`);
  409 `This team has 4 monitors. Move them to another team or to organization
  level first.` while any monitor is in it. `teams.services.delete_team`, in this
  order: the team looked up (404), the caller's role checked (403), so a caller
  who may not delete never takes the lock below; then, in one transaction, the
  monitors' team foreign key set `IMMEDIATE` by its name, the organization's row
  locked, the caller's role read again under it (`members.require_again`), the
  team's row locked (404 if a delete committed meanwhile), and the `DELETE`, whose
  foreign key violation (SQLSTATE 23503, matched by name) is the 409. It writes
  one log line, `team_deleted`, with who did it and the team's name as locked.
- `PUT /t/<slug>/monitors/<id>/team/` `{"team_id": <id> | null}`, by the owner or
  an admin (`MOVE_MONITOR`): 200 with the monitor. `monitors.services.move_monitor`
  locks the monitor's row (as every change to a monitor does, ADR 0036), sets the
  same foreign key `IMMEDIATE`, and updates `team_id` alone; the same team again
  writes nothing. Checks, hourly rows, incidents and alerts reference the
  monitor, not its team, so they stay with it; an open incident stays open; the
  contact is unchanged.
- `core.db.check_at_each_statement(constraint)`, the `SET CONSTRAINTS ...
  IMMEDIATE` of one named constraint, now shared by `create_monitor`,
  `move_monitor` and `delete_team`.
- Tests: `tests/teams/test_team_admin.py`, `tests/monitors/test_moving_monitors.py`;
  the race on two connections, `tests/teams/test_team_delete_race.py`; each route
  per role in `tests/orgs/test_route_actions.py`; the tenancy test's new cases.

**Measured.** The race, in its four orders: a team deleted while a monitor is
created in it, or moved into it, answers 409 to the delete when the monitor's
write commits first, and 400 on `team_id` to the monitor's write when the delete
commits first; never a 500, never a monitor in a team that is gone. Without the
`IMMEDIATE` on the delete, the first order answers 500 at the commit; without it
on the create or the move, the second does. Also on two connections: two deletes
of one team take turns, the second a 404; a delete while a monitor is being moved
out of the team answers 409 at once (its foreign key check sees the monitor's
committed row, and the move's row lock does not stop it), and the same delete
after the move, 204; a member who may not delete gets 403 without waiting for an
organization's lock someone else holds. Queries per request, counted in the tests
(savepoints included): creating a team 8; renaming 10 by a lead (9 by an admin,
whose team roles are never read), the same for 1 and 20 people; deleting 12, the
same for 1 and 20 people; moving a monitor 11, the same for 1 and 20 checks and
incidents.

**Choices made while building it.**

How a delete finds the team's monitors:

| Option | Gives | Costs |
| --- | --- | --- |
| Count the monitors first (Django's `PROTECT`, or a `COUNT`), then delete with the foreign key `IMMEDIATE` as a backstop (the design's wording, 3.8) | the common case refused without a failed statement | two paths to one answer; measured, the first is never needed: with the foreign key checked at the statement, removing the count left every test green, so it would be untested code |
| **The foreign key alone, checked at the `DELETE`** (chosen) | one path, taken by every refused delete and by the race; a monitor committed while the `DELETE` waited for the team's row is seen, which a count made before it would miss | a refused delete runs the `DELETE` and rolls it back in a savepoint, its cascade to `team_members` included; the count in the message is taken after it |

The model's `PROTECT` stays: it guards any other caller of `Team.delete()`.

Whether deleting a team takes the organization's lock: yes, as the design's lock
order says (3.8). It ends the team's memberships, so it takes turns with every
other change to people, "Team leads and team members"'s second part included; the
team row comes after the organization's. Renaming and creating take no such lock:
they change no one's place.

Which changes write a log line until "Audit recording":

| Option | Gives | Costs |
| --- | --- | --- |
| **The delete only** (chosen) | the one change here that ends people's places in teams logs as every change to people does (`members.log_change`, with the account's id and the organization), and it already holds both | creating, renaming and moving leave no line, as creating, changing and deleting a monitor leave none today |
| Every change here | an operator sees who renamed a team or moved a monitor | the services that take an `Actor` hold no account id or organization row, so each would need the caller's membership too, for lines "Audit recording" replaces with entries that already list team actions and moves |

Which name a 409 names: the name as sent, as a monitor's 409 does. Naming the
team that holds it ("ERP" for "erp") needs a second query after the violation,
which may find nothing if that team is renamed meanwhile.

**Where it differs from the design, and why.**

- The design (4.4) puts organization actions (creating a team, moving a monitor)
  in the view's permission class, `Allows(action)`, which answers 403 before the
  id or the body is read. Each service checks its own action instead, so on all
  four routes a 404 (no such team or monitor) and a 400 (an invalid body, an
  unknown `team_id`) come before the 403. The published contract
  (`config/api_description.py`) already said so for every change on a monitor,
  and now says it for teams; teams and monitors are read by every member, so
  answering 404 or 400 first tells nobody anything they cannot read. The 403
  comes first only for the organization's people, as before. Agreed on
  2026-12-03; [ADR 0036](0036-visibility-inside-an-organization.md) records it
  too.
- The delete reads no monitor before the `DELETE` (above).
- The ticket's 409 adds "deleted monitors count until they are purged"; the
  design adds it once soft-deleted monitors exist, and they do not yet.

**Left for later, with where it starts.**

- API keys of a team ("API keys for scripts"): a team with usable keys is refused
  like one with monitors, and its ended keys deleted with it, in
  `teams.services._delete_unless_in_use`.
- Soft-deleted monitors: they keep their `team_id`, so the foreign key already
  refuses the team until they are purged; the 409 then says so.
- `team_member_problems()` after every lifecycle test, and dropping restored team
  rows of people removed since: with the second part and "Remove, leave, rejoin,
  deactivate", which write and end team memberships (P5 only deletes them, with
  their team).
- An entry per change in the audit log ("Audit recording"); until then only the
  delete writes a log line, as the changes to people do.

**When to revisit.**

- A team deleted by mistake, with its roster, asked back: nothing restores one
  but a per-organization restore (ADR 0029). Then a confirmation step, or soft
  deletion of teams.
- Admins moving many monitors in a row, more than about 10 a day in one
  organization (from the audit log, once it exists): a call that moves several
  at once, or a team chosen on the monitors' list.
- A deployment whose database's character type differs from the image's
  `en_US.utf8`: Postgres's whitespace could then differ from Python's, and a name
  the API trimmed could still break `ck_team_name_trimmed` as a 500. Measured on
  `en_US.utf8`: no character from U+0001 to U+30FF, or from U+FE00 to U+FF0F,
  that Postgres's `\s` matches is left by `str.strip`. Then map that constraint
  to a 400 on `name`.

## Amended 2026-12-03: a team's people, built

The second part of "Team leads and team members" (slice P6 of the design, section
9.1); with the first part, above, the ticket is built.

**Built.**

- `POST /t/<slug>/teams/<id>/members/` `{"email", "role"}`: an active member of
  the organization, found by email in any case, joins the team. The team's lead
  adds a `member` (`ADD_TEAM_MEMBER` on that team); the owner and admins add
  either role (`SET_TEAM_LEAD` for a `lead`). 201 with the roster entry
  `{"id", "email", "role", "added_at"}`, `id` being the membership's. 400
  `{"email": ["No active member of this organization has this email."]}` alike
  for an email with no account, another organization's member's, and one whose
  account is removed while the request waits; 409 `{"detail": "dan@acme.test is already in this
  team."}` from `uq_team_member`, in either role.
- `PATCH /t/<slug>/teams/<id>/members/<membership id>/` `{"role"}`, by the owner
  or an admin (`SET_TEAM_LEAD`), a lead's own role included: 200 with the entry;
  the same role again writes nothing and logs nothing; 404 `Membership 14 is not
  in team 3.` for anyone not in that team, and for a place whose account is gone
  (deleted from the shell; no API deletes one yet), which `DELETE` still clears.
- `DELETE` on the same path: 204. Leaving (the caller's own place) needs no
  action; someone else's place needs the action of the role they hold there,
  `REMOVE_TEAM_MEMBER` on that team for a `member` (the lead, the owner, admins)
  and `SET_TEAM_LEAD` for a `lead` (the owner, admins). Their membership of the
  organization and their other teams stay.
- A team may be left with no lead, by leaving or by an admin's `PATCH`: nothing
  refuses it, and the owner and admins hold every lead power in every team.
- `GET /t/<slug>/` gains `teams`, the caller's `[{"id", "name", "role"}]`, by
  name ignoring case (`teams.services.teams_of`): one query more, the same for
  any number of teams.
- The three services, in `teams/services.py`, in this order: the action checked
  on the request's membership (403 without taking any lock); then, in one
  transaction, the organization's row locked (`members.lock_organization`), the
  caller's membership read again (`members.read_again`, split out of
  `require_again`), the team's row locked `FOR NO KEY UPDATE` (404 if a delete
  committed meanwhile), and for a change or a removal the person's place locked
  (`FOR UPDATE OF team_members`, 404 if it is gone); the action is then checked
  again on what was read under the locks, the person to add looked up among the
  active members (`members.active_member_with_email`), and the row written. A
  role changed, a person removed or a place changed while the request waited is
  judged as it is once the locks are held.
- One log line per change, `team_member_added`, `team_member_role_changed`,
  `team_member_removed` or `team_left`, with who did it, the organization, and
  `team_id` and `membership_id` as fields of their own (`members.log_change`
  takes them as keywords; the lines it wrote before are unchanged).
- Tests: `tests/teams/test_team_members.py` (each route, who may, the order of
  answers, Dan in two teams with a role in each, the last lead leaving or
  demoted, the log lines, queries), `tests/teams/test_team_member_races.py` (two
  connections), `tests/orgs/test_organization_details.py` (`teams`), each route
  per role in `tests/orgs/test_route_actions.py`, and the tenancy test.
  `team_member_problems()` and `owner_problems()` are empty after every test of
  the two new files.

**Measured.** Queries per request, counted in the tests with savepoints: adding
14 by a lead (whose team roles are read twice, before and under the locks),
changing a role 11 by an admin (whose team roles are never read), removing 13
by a lead, each the same for 1 and 20 people in the team; `GET /t/<slug>/` 3 for
0, 1 and 20 teams (2 before). On two connections: the same person added twice,
one 201 and one 409; a lead made a member while their add waits, 403 and nobody
added; a person whose account is removed while their add waits, 400; someone
added to a team being deleted, 404, and a team deleted while someone is being
added, 204 with their place gone; a member made lead while a lead's removal of
them waits, 403; a caller who may not add, change a role or take someone out,
403 without waiting for the organization's lock someone else holds. Each of these mutations fails at least
one test: no check before the locks, no check again under them (each on adding,
changing and removing), a lead's add or removal checked as a member's, leaving
checked like a removal, a role change checked as `CHANGE_TEAM` on the team, the
organization's lock replaced by a plain read, the 409 not mapped, the same role
written again.

**Choices made while building it.**

Which answer comes first on adding, the role's 403 or the 400 of an email no
active member has (agreed with the coordinator on 2026-12-03):

| Option | Gives | Costs |
| --- | --- | --- |
| Every 400 before the 403, as on every other change to a team or a monitor | one order for all of them | any member, even one in no team, learns whether an email is a member's (400 if not, 403 if so), people in no team included, whom no roster shows: the member list, the owner's and admins', read one email at a time |
| **404 for the team, 400 for the body's form (the email's syntax, the role), then the 403, then the 400 of an email no active member has, then the 409** (chosen) | only a caller who may add learns whether an email is a member's, as the design (4.5) accepts for leads; the body is still checked before the role, as elsewhere | one more exception to describe: `config/api_description.py`, README and the operation's description say it |

Where the role is judged under the locks:

| Option | Gives | Costs |
| --- | --- | --- |
| Right after the caller is read again, before the team's row (`members.require_again`, as the ticket names it) | the shape of `delete_team` and the invites | a team deleted meanwhile answers 403 to its lead (whose place went with it) and 404 to an admin; a removal's action depends on the person's role, which is read only after the team's row, so removals would need a second shape |
| **After the team's row, and the person's place when there is one** (chosen) | one shape for the three services; a team gone meanwhile is a 404 for everyone; a member made lead meanwhile is judged as a lead | the role is judged a few statements after the caller is read; nothing can change between, since every writer of team places, deleting a team included, holds the organization's row first |

How the team's row is locked:

| Option | Gives | Costs |
| --- | --- | --- |
| `FOR SHARE` (the design, 3.8) | the weakest lock that keeps the row from being deleted | Django's ORM cannot write it: raw SQL in a service that is otherwise ORM |
| **`FOR NO KEY UPDATE`, `select_for_update(no_key=True)`** (chosen) | the ORM's own; blocks a delete of the team, and not the `FOR KEY SHARE` a new monitor's foreign key check takes | two of them cannot share the row, where `FOR SHARE` could; they never do, since changes to a team's people already take turns on the organization's row. A rename waits for either |

Today the team's row adds no protection a test can show: `delete_team` takes the
organization's row first, so it already waits. The lock is the ticket's lock
order, and it keeps `team_members.team_id`, checked only at the commit, safe from
any later code that deletes a team without the organization's lock.

How a second add of the same person is refused: by `uq_team_member` alone, the
`INSERT` in a savepoint, as team names are by `uq_team_name`. A read before it
would be a second path to the same 409 that no test needs while the
organization's lock serializes the writers; the savepoint lets the transaction
go on, which "Audit recording" will need to write its entry in it.

Which action a removal needs: that of the role the person holds in the team,
as the design's route map says; the two maps (`ADD_ACTION`, `REMOVE_ACTION`) sit
in `teams/services.py` next to the services, as `INVITE_ACTION` sits in
`orgs/invites.py`. Leaving is decided by who acts (`Actor.membership_id`), not by
a role.

**Where it differs from the ticket and the design, and why.**

- The ticket has the caller's role read again with `members.require_again` right
  after the organization's lock, then the team's row; the caller is read again
  there (`members.read_again`), and the role judged after the team's row (above).
- The design (3.8) locks the team's row `FOR SHARE`; it is `FOR NO KEY UPDATE`
  (above).
- The design (7.3) gives the email's 400 to `NotAnActiveMember`; it is its own
  error, `NoActiveMemberWithEmail`, with its message and field, and
  `NotAnActiveMember` stays for `contact` (2026-12-10: for the field the caller
  names, `contact_id` by default, since the contact is set by that field; ADR
  0035, amended 2026-12-10).

**Left for later, with where it starts.**

- Ending a person's places in teams when they leave or are removed from the
  organization: built 2026-12-26 (`orgs.departures`, ADR 0014, amended that day). It
  takes the organization's row first, as these services do, and deletes the person's
  `team_members` rows in the same transaction.
- An entry per change in the audit log ("Audit recording"): the log lines until
  then.
- Inviting someone straight into a team, and a warning for a team with no lead:
  not scheduled (the ticket's "Out of scope").
- `make seed` still writes `ERP`'s people through the ORM.

**When to revisit.**

- Admins doing lead-only work in a team with no lead, more than once a week in
  one organization (from the audit log, once it exists): count teams with no
  lead in the organization summary (design, 4.5).
- Changes to people waiting on the organization's row: the 95th percentile of
  their lock waits above about 100 ms, from the requests' durations (Postgres's
  `log_lock_waits` gives the time but, since [0017](0017-json-logs-and-request-ids.md)'s
  amendment of 2026-12-25, not the row or the statement): lock the team's row alone for its places, with removal
  from the organization then taking each of the person's team rows.
- An organization onboarding many people at once, more than about 20 adds to one
  team in an hour (from the log lines): a call that adds several emails.
