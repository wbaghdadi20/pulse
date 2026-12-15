# 36. Who reads what inside an organization, and how every change is held to its action

- Status: accepted, 2026-12-02. Decided by the owner. Built, amended
  2026-12-02 ("No credentials in monitor URLs": the URL rule and `migrate_all`'s
  preflight) and 2026-12-02 ("Roles and who may do what": every member reads
  every monitor, and every change is held to its action). Amended twice on
  2026-12-03: the changes to teams and moving monitors follow the same order of
  answers; putting someone in a team answers the role's 403 before the 400 of an
  email that is no member's. Amended 2026-12-15: the second factor's 403 in the
  order of answers (below).
  Who reads what is question Q2 of the design, decided on
  2026-12-02: everyone in the organization reads everything in it. How a change
  is held to its action is an engineering choice.
- Supersedes, once built: the rule of [ADR 0014](0014-ownership.md) (amended
  2026-11-20) that inside an organization a member reaches a monitor only as its
  assignee; the planning decision of 2026-11-22 "Monitors are private to their
  monitor owner, the admins and the organization owner. No teams for now."; and
  the visibility of the parked ADR 0031 (owners and admins every monitor,
  members their own). ADR 0014 carries a dated note pointing here.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 4.2 to 4.4. Roles: [ADR 0035](0035-roles-in-two-scopes.md). Teams:
  [ADR 0034](0034-teams.md).

## Context

Today a member reads and changes only the monitors assigned to them:
`monitors.services._monitors(caller)` keeps the monitors whose assignee is the
caller's membership, and every route that takes a monitor id goes through it,
so another member's monitor answers 404 like an id never used ([ADR 0014](0014-ownership.md)). A
monitor assigned to nobody is checked but out of reach of every API call
(ARCHITECTURE.md, Known limits).

Teams change the question. Monitors belong to a team or to the organization
(ADR 0034), people belong to teams with a role (ADR 0035), and a person on call
for one team's service may depend on monitors of other teams. The wall between parties that must not see
each other is the organization, one schema each
([ADR 0026](0026-schema-per-tenant.md)); this record is about what people inside
one organization see of each other's work, and how a change is kept to the
people allowed to make it.

## Options

Who reads what (question Q2, decided 2026-12-02):

| Option | Gives | Costs |
| --- | --- | --- |
| **V1. Every member reads everything in the organization (teams, rosters, every monitor with its checks, uptime, counts and incidents); changes depend on the caller's roles** (chosen) | what comparable tools do by default: teams are for ownership and routing, not secrecy (Sentry: team membership is open by default; Grafana: teams are not isolated in silos; PagerDuty: private teams are an opt-in). Someone on call for ERP reads the Payroll monitor their service depends on. A refusal is an honest 403 on something the caller can see. A monitor assigned to nobody (with no contact, ADR 0034) is reachable again | every member, including one in no team, reads every monitor's URL and assertions: a token in a URL's query string is seen by the whole organization. Team rosters show colleagues' emails to every member. If two groups must not see each other, they need two organizations. Reads no longer filter, so a change whose check is forgotten would be allowed (the guard below) |
| V2. Team-scoped: a person reads the monitors of their teams; a team member reads them, a lead reads and changes them; the owner and admins read and change everything (the project owner's earlier lean) | closest to the earlier decision, extended to teams: what a person sees is what they answer for; URLs and assertions stay inside the team. The filter stays in the query, as ADR 0014 chose, so a forgotten check is not also a leak | every list and read filters by the caller's teams, and a monitor of another team answers 404, as another member's does today. A person in no team sees nothing. Dependencies across teams are invisible. A team member who only reads cannot fix their own team's monitor. Tools that offer this keep it as an opt-in for a few teams |
| V3. As today: a member reads only the monitors assigned to them | nothing changes | a team would own monitors that its own members cannot see |
| V4. V1 with a per-team switch built now: `visibility` `organization` (the default) or `members` | open by default and closable per team, the shape of PagerDuty's private teams and GitHub's secret teams | V2's filter in the read function and tests for both values, for a switch no team would set while organizations have one team |
| V5. Team-scoped reading, but anyone may join any team (Sentry's open membership) | open in practice, closable | in Pulse joining a team grants changes, not only reads |

V1 can take on V4 later at the cost of one filter, as long as every read goes
through one function: `_monitors(caller)` for monitors, `get_team` and
`list_teams` for teams.

Where a client whose staff log in belongs (Q2, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| A team in the company's organization, read by team (V2 or V4), or a viewer role scoped to a client | one organization; one view across clients | team names, rosters, the organization summary, the audit log and every later feature must filter by client; one forgotten filter shows client A to client B, which one schema per organization exists to prevent |
| **An organization of its own** (chosen) | the wall Pulse already has; inside it V1 is right, since everything there is the client's | the company's developers need a membership in each client's organization; no view across clients until one is built; monitors made in the company's organization are recreated in the client's |

Credentials inside monitors (Q2, decided). Today a URL such as
`https://user:s3cret@host/health` or `https://host/health?token=abc` is accepted
(`monitors/validators.py`) and returned to every reader of the monitor; under V1,
every member of the organization:

| Option | Gives | Costs |
| --- | --- | --- |
| Accept them, as today | a password can be put in the URL of a target that needs one | every reader of the monitor reads the password: under V1 the whole organization, under V2 still the team, the admins and every backup |
| Return the URL masked (`https://***@host/`) | the stored value still works | the secret stays in the database, its backups and any log of the URL; a client that reads a monitor and writes it back loses the password |
| **Refuse a user name or password in the URL now; make every credential field added later write-only** (chosen) | a credential is out of every answer, log and screenshot, not only out of other teams' sight | a target that needs credentials cannot be monitored until authenticated checks exist; a token in a query string cannot be told from an ordinary parameter, so it is only warned against |

How a change is held to its action (engineering; it would hold under any reading rule):

| Option | Gives | Costs |
| --- | --- | --- |
| A role check in each view | nothing new to learn | the one that is forgotten is the hole, as ADR 0014 found for owners |
| DRF object permissions (`has_object_permission`) | the framework's mechanism | each plain `APIView` must remember `check_object_permissions`; the forgotten call fails open |
| A function that loads a monitor for a change, given the action | a view must name an action to get the monitor | the same monitor also comes from the read function, and the write services accept it from either: the check can still be skipped, or the wrong action named (a delete checked as a change) |
| **Every write service takes the actor and checks its own action before writing; one test calls every unsafe tenant route as a member in no team, another calls each route per role from a map of routes to actions** (chosen) | the action is bound to the operation, inside the service: a view can neither skip it nor name the wrong one. A route with no check, or the wrong one, fails a test built from the URL configuration and the role table | each write service has the actor as its first argument; the map of routes to actions is one more table to keep next to the role table |

What a refusal answers:

| Option | Gives | Costs |
| --- | --- | --- |
| 404 for everything the caller may not change | reveals nothing | under V1 the caller can read the monitor: a 404 on a change would be untrue |
| **403 `role_not_allowed` for a change the role does not allow on something the caller can read; 404 for what they cannot read or what is not there** (another organization's ids, an unknown team, and, once the per-team switch exists, a monitor of a team closed to the caller) | honest; another organization's rows are still out of reach, being in another schema | two answers to keep apart, as ADR 0031 already had |

## Decision

**Who reads what (decided by the project owner, Q2): V1.** Every member of an
organization reads everything in it: teams, rosters, every monitor with its
checks, uptime, breakdown and incidents. Teams decide who changes what (ADR 0035)
and, later, who is alerted.

- **One read function.** Every read of a monitor goes through
  `monitors.services._monitors(caller)` (`get_monitor(pk, caller)` and
  `list_monitors(caller)`, which gains `?team=<id>`), and every read of a team
  through `teams.services.get_team` and `list_teams`. The per-team "members
  only" switch (V4) is not built now; when it is, it is a filter in those
  functions.
- **A client whose staff must log in gets an organization of its own**, never a
  team in the company's. The company's developers who serve it get a membership
  there, in a team such as "Managed by us". Its monitors made in the company's
  organization are recreated in its own, and the old ones put in maintenance
  and deleted after 91 days, when their hourly history has aged out anyway; a
  client known to want a login gets its organization from the start.
- **No credentials in monitor URLs.** `validate_http_url` refuses a URL with a
  user name or password, on create and on a change of `url`, with a 400 on
  `url`. Its help text says every member of the organization reads the URL and a
  token must not be put in it. `migrate_all` refuses to migrate any schema
  while a monitor of any organization has one, and names each (a preflight over
  every organization, with the same refusal kept in the data migration as a
  backstop), so none is left readable by the whole organization when reads
  open.
- **Every credential field added later is write-only**: never returned (a
  `"set": true` marker instead), kept when an update sends `null`, never logged
  or sent in an alert, encrypted at rest, and no role can reveal it. A header
  that can carry a token is secret as a whole.

Why, in plain words. Someone on call needs to see what their service depends
on; comparable tools keep teams open by default, and what their users regret is
having no way to close a part, which the one read function keeps cheap. The
secret in a monitor is a credential, and refusing it removes it from every
answer, which hiding monitors from other teams would not. A client is a party
that must not see other parties, and that is what an organization is.
Example: at 2 a.m. Dan, on call for Payroll, sees Payroll's login failing and
ERP's `erp-login` failing in the same minute. Both use single sign-on, so he
calls its owner instead of debugging Payroll; under V2 he would see Payroll's
monitor only. And `https://deploy:s3cret@erp.example.com/health` answers 400 on
`url`, so that password is never in an answer, a log line or a screenshot.

**How every change is held to its action (engineering):**

- Every service that changes a monitor takes the actor first and calls
  `policy.require` for its own action on the monitor's team before writing:
  `update_monitor` (`CHANGE_MONITOR`, plus `PUBLISH_MONITOR` when `is_public`
  changes or a public monitor is renamed, and `LONG_MAINTENANCE` when
  `maintenance_until` changes to a time later than both the current end and 24
  hours after the window's start),
  `delete_monitor`,
  `check_monitor_now`, `open_incident_by_hand` (plus `PUBLISH_MONITOR` on a
  public monitor), `move_monitor`; `create_monitor` checks `CREATE_MONITOR` on
  the body's team (with `team_id` null, on no team, so the organization table
  decides), `PUBLISH_MONITOR` when `is_public` is true, and
  `LONG_MAINTENANCE` when `maintenance_until` is more than 24 hours ahead, after
  the body is validated. The system paths take no actor: the scheduled check, and
  `evaluate_incidents` opening incidents through `open_incident_for`. Team
  services follow the same pattern.
- `tests/orgs/test_every_route.py`, which calls every route as a member of
  another organization and as a person in no organization, gains a member of the
  organization in no team: every `POST`, `PUT`, `PATCH` and `DELETE` of every
  route under `/t/<slug>/` answers 403, each with a valid body, except a written
  list (leaving a team, stepping down as a monitor's contact, personal
  destinations). A per-role test drives each route of the design's map (4.4) as
  an admin, a lead and a member of the monitor's team, and a lead of another
  team, against the role table.
- A refused change is 403 `{"detail": "Your role does not allow this.", "code":
  "role_not_allowed"}`; 404 stays for what the caller cannot read or what does
  not exist in this organization.
- The organization's member list (every member, with their organization role,
  and the invites) stays with the owner and admins, as the invites work has it:
  it is administration. A team's roster (membership id, email, role, date added)
  is readable by whoever reads the team's monitors.
- The public status page is unchanged: public monitors only, read by anyone.

Why, in plain words: once reads no longer filter by person, a forgotten check
means "allowed". Binding the action inside the service, and testing every
unsafe route as a member in no team, turns that mistake into a failing test.
Example: a later route `POST /t/acme/monitors/41/pause/` added without a check
would let Carol, in no team, pause ERP's monitor; the tenancy test's fourth
caller gets 200 instead of 403 and fails.

## Consequences

Of the guard:

- A change can no longer reach a monitor without the check of its own action,
  and a test fails for a route without its check or with the wrong one.
- `tests/monitors/test_assigned_to_another_member.py` becomes a test of
  another team's monitors.
- Tickets written for the old rule change with it: "Tags", "Personal and monitor
  destinations" and "Assign, release, transfer ownership" assumed a colleague's
  monitor answers 404.

With V1:

- A monitor with no contact (today: assigned to nobody) is reachable again, by
  every member; one in no team is changed by the owner and admins only (ADR
  0035).
- Inside an organization a refusal tells the caller that the monitor exists; they
  can list every monitor anyway.
- Every member reads every URL, assertion and roster (SECURITY.md, planned part
  of attack 2). A user name or password in a URL is refused; a token in a query
  string is not detectable and is only warned against.
- A target that needs credentials cannot be monitored until authenticated
  checks exist.
- The organization summary can open to every member.
- Two groups that must not see each other need two organizations until the
  per-team switch is built.

## When to revisit

- **Someone must not see another team's monitors**, and a separate organization
  is too much: the per-team switch (V4) in the read functions, `organization` by
  default. Signal: the request itself; there is nothing to measure before it.
- **A client's staff must log in**: the client's own organization, as decided;
  then a `viewer` role (ADR 0035) for its staff who only look.
- **Authenticated checks are built** (a service that can only be checked with
  credentials): their credential fields are write-only from the first version,
  as decided above.
- **Tokens found in monitor URLs' query strings**: a count of `token=`, `key=` or
  `secret=` in `monitors.url`, per organization, above zero once the help text
  has warned. Credentials in headers, held apart from the URL and shown to
  nobody, then refusing such parameters.
- **A new write route is added**: its line in the map of routes to actions, or
  the per-role test fails it.

## Amended 2026-12-02: what "No credentials in monitor URLs" built

**Built.**

- `validate_http_url` (`monitors/validators.py`) refuses a URL with an `@` in
  its authority: a user name, a password or both before the host, empty or
  percent-encoded included. A `POST` or a `PATCH` that sends one answers 400
  `{"url": ["A URL must not hold a user name or password: every member of the
  organization can read it."]}`. An `@` in the path, the query or the fragment is
  accepted. The `url` description in `/docs` says every member of the
  organization can read it and that no token or other secret belongs in it;
  creating a monitor says the same, and both 400s show the refusal as an example.
- **A preflight in `migrate_all`** (`orgs/preflight.py`). Before it migrates any
  schema, `public` included, `migrate_all` asks every organization for what a
  migration of this code would refuse, and migrates nothing while one answers.
  Each refusal is one line, the organization's slug and the monitor's id, never
  its URL: `globex, monitor 7: a user name or password in its URL`.
  `migrate_all --preflight` does the same and stops there (`migrate_all would
  migrate nothing: ...` when it finds one), printing
  `Nothing to refuse in 200 organizations.` when nothing is found; the README's
  _Running one_ runs it with the new image before the new code starts, and
  `make preflight` runs it too. It waits for a lock at most as long as the
  migrations do (5 s), and a schema it cannot read, behind a lock or through a
  fault of a check, stops it with the organization's slug, nothing migrated.
- **The backstop**, `monitors.0017_no_credentials_in_urls`: no schema change; in
  a schema holding such a monitor it raises, naming each, for a migration run
  without `migrate_all` (`migrate_schemas`, a test). Undone, it does nothing.

Where the refusal runs (design 3.7, engineering):

| Option | Gives | Costs |
| --- | --- | --- |
| The refusal inside each migration only | nothing to build | `migrate_all` stops at the first schema that refuses, with the organizations before it migrated under the new code; one organization's monitors named per attempt, so an operator may run it once per organization |
| **A preflight in `migrate_all`, the refusal kept in the migration as a backstop** (chosen) | every organization checked before any schema is migrated; every refused monitor named at once; nothing migrated while one is found; `migrate_all --preflight` runs the checks alone, with the new image, before the new code starts | a list of checks next to `migrate_all`, each rule written twice (the check and the migration); the preflight reads every organization's schema at every `migrate_all` (measured below) |
| A separate command | the same checks | one more command for the operator to remember before every release; `migrate_all` itself would still stop halfway |

**How a check plugs in.** A check is `Check(migration, problem, find)`: the
migration it guards, the words of each refusal, and a function that gets a cursor
in one organization's schema and answers the ids of the monitors it refuses.
`migrate_all.PREFLIGHT_CHECKS` lists them. The runner reads `public.organizations`
in plain SQL, oldest first as `migrate_all` migrates them, and asks a check only
in a schema whose `django_migrations` lacks its migration and holds one of its
app's: a schema that is missing is left to `migrate_all`, which names it when it
fails there, and one before its app's first migration has no table to read. A
check reads in plain SQL, never through the models, which describe the columns as
they are after every migration of the code. "Expected status classes and codes"
adds its check to `monitors/preflight.py` and to `PREFLIGHT_CHECKS`, and keeps the
same refusal in its migration; a test fails for a check whose migration is not in
the code.

Where the checks are listed:

| Option | Gives | Costs |
| --- | --- | --- |
| **By hand, in `migrate_all`** (chosen) | one place that says what a release refuses, in order; a check is a line there and a function next to its app | every pull request with a refusing migration edits a file of `orgs` |
| Each tenant app declares its own (an attribute of its `AppConfig`, or a `preflight` module found by name, as Django's admin finds `admin.py`) | `orgs` names no app | a check that is not found does not run, and nothing says so; no one place to read |
| A setting | no code to change | a setting for what must ship with its migration and never differ between deployments |

How a check tells credentials from an ordinary `@`:

| Option | Gives | Costs |
| --- | --- | --- |
| **SQL keeps the URLs holding an `@`; the migration's rule, copied next to the check, decides** (chosen) | the preflight refuses exactly what the migration it stands in for refuses, a test holding the two together; the database sends only the candidates | URLs with an `@` elsewhere, in a query string, travel to Python too; the rule is written three times (the validator, the check, the migration) |
| A Postgres regular expression for "an `@` before the first `/`, `?` or `#`" | no row leaves the database | a second URL parser, which can disagree with `urlsplit` on a case nobody tested ([ADR 0015](0015-ssrf-guard.md) reads the host with the parser the request uses for that reason) |
| The `Monitor` model and the validator | the usual Django way | the model describes the columns after every migration: the expected-status check reads a column its own migration drops |

The migration keeps its own copy of the rule, as earlier data migrations keep
their constants, so a later change to the validator does not change what an
applied migration did; the check keeps the same copy, not the validator's, since
it must refuse what that migration refuses, or the backstop would stop
`migrate_all` halfway after a preflight that passed. Both judge stored rows, which
may have been written without the API: one with an `@` that `urlsplit` cannot read
at all (`https://u:p@host]/`) is refused too, since httpx may still read
credentials in it. `urlsplit` and httpx, which sends the request, end the
authority at the same characters (`/`, `?`, `#`) and take the userinfo up to its
last `@`, so a URL the validator accepts sends no credentials.

**Measured** on one machine, 200 organizations with 3 monitors each, each URL with
an `@` in its query string. The preflight alone: 0.09 s when every schema has the
migration (2 queries per organization), 0.22 s when the check runs in each (5
queries per organization: the two reads, the search path, the check). `migrate_all`
with nothing to apply takes 6.8 s on them, so the preflight adds 1 to 3%.
`migrate_all --preflight` in a one-off container: 1.9 s, mostly starting Django.

**Where it differs from the decision above, or the design, and why.**

- `http://@host/`, an empty user name, is refused too: the rule is "no `@` in the
  authority", the one test that also covers what clients send as credentials but
  people do not read as such. Nothing is lost: the URL means the same without it.
- The refusal and the help text say every member of the organization can read the
  URL before that is so: until "Roles and who may do what" is built, a member
  reads the monitors whose contact they are (and the operator, the dumps and a
  restore read all). The text is the decided one (design, TR-7), shipped first so
  that no credential is in a URL when reading opens.
- The template is not asked: it is cloned without rows, and its migration keeps
  the refusal anyway. Until a refused `migrate_all` runs again, the template is
  behind the code too, so the new code refuses signups (503) while it runs.
- A refusal counts monitors, not refusals: one monitor two checks refuse is one of
  "N monitors", on two lines.
- `make up` runs `migrate_all` before it replaces the running version, so a URL
  with credentials that version stores after the preflight is refused only by the
  backstop, at its schema, with the organizations before it migrated. _Running
  one_ starts the new code first, whose validator refuses such a URL, and its
  `migrate_all` checks again.
- What an operator does about a refusal is in the README's _Troubleshooting_: the
  monitor's contact changes its URL or deletes it with the version still running;
  for a monitor nobody reaches through the API, the operator removes the user
  name and password in SQL, without reading them.

**When to revisit.**

- `time make preflight` shows more than a minute over every organization (0.22 s
  per 200 above, plus about 2 s to start): one query per check across every
  schema (`UNION ALL`), or the schemas read on several connections.
- Every deployed database has applied `monitors.0017` (no deployment runs a
  version older than the one that brings it): its check can leave
  `PREFLIGHT_CHECKS`, so the preflight's cost follows the refusals still possible;
  the migration stays.
- A refusing migration comes to an app other than `monitors`: `Refusal` names a
  row of that app instead of a monitor; and if the list in `orgs` is edited more
  often than read, each app declares its own checks (the second option above).
- Tokens found in query strings: as decided above.

## Amended 2026-12-02: what "Roles and who may do what" built

**Built.**

- **V1.** `monitors.services._monitors(caller)` no longer filters: every member
  reads every monitor of the organization, its uptime and its incidents, through
  `get_monitor(pk, caller)` and `list_monitors(caller, team)`. `caller` is an
  `orgs.policy.Actor` ([ADR 0035](0035-roles-in-two-scopes.md)), not a membership,
  so an API key will read through the same function. Teams were already read by
  every member (`teams.services.get_team`, `list_teams`). The per-team switch is
  not built.
- **Every change held to its action.** `create_monitor(actor, data)`
  (`CREATE_MONITOR` on the body's team, `PUBLISH_MONITOR` when `is_public`),
  `update_monitor(actor, monitor, changes)` (`CHANGE_MONITOR`; `PUBLISH_MONITOR`
  when `is_public` changes or a public monitor is renamed; `SET_CONTACT` when the
  contact changes, which no route does yet), `delete_monitor(actor, monitor)`
  (`DELETE_MONITOR`), `check_monitor_now(actor, monitor)` (`CHECK_MONITOR`) and
  `open_incident_by_hand(actor, monitor, cause, kind)` (`OPEN_INCIDENT`, and
  `PUBLISH_MONITOR` on a public monitor). The scheduled check, `check_monitor`,
  and `open_incident_for` take no actor. The views only hand the actor over
  (`orgs.permissions.current_actor`).
- **Answers.** A refused change is 403 `{"detail": "Your role does not allow
  this.", "code": "role_not_allowed"}`, documented on each changing operation of
  `docs/openapi.yaml`. A request is answered in this order: 404 for a monitor that
  is not in this organization, 400 for an invalid body (on a create, an unknown
  `team_id` included), then the role's 403.
- **The guards.** `tests/orgs/test_every_route.py` calls every route as a fourth
  caller, a member of acme in no team, who reads what the owner reads and gets 403
  `role_not_allowed` on every unsafe method of every tenant route but
  `READER_MAY_CHANGE`, empty today. `tests/orgs/test_route_actions.py` holds the
  map of routes to actions (thirteen uses of five routes) and calls each as the
  owner, an admin, a lead and a member of ERP, a lead of Payroll and a member in no
  team, on an ERP monitor and on one in no team, public and private where it
  matters, against the role table as `tests/orgs/test_policy.py` writes it out; a
  changing route with no use in the map fails it. Measured on the whole suite:
  removing the check of check-now fails 8 tests (2 in the tenancy test, 1 in
  `test_route_actions.py`, 4 in `tests/monitors/test_monitors_of_another_team.py`,
  1 in `tests/orgs/test_seed.py`); checking `DELETE` as a change fails 2
  (`test_route_actions.py`, `test_seed.py`).

**Choices made while building it.**

What a change is judged on, when another one may be committed in between (a lead
publishes the monitor while a team member renames it; later, an admin moves it to
another team):

| Option | Gives | Costs |
| --- | --- | --- |
| The monitor as the view read it | nothing more | a team member can rename a monitor a lead published a moment ago, writing on the public page without `PUBLISH_MONITOR`; a change can be judged on a team the monitor has left |
| A lock for opening an incident by hand only (the design) | the incident's race closed | the rename's stays open |
| **Every change re-reads the monitor's team, name and `is_public` under a row lock** (chosen: update, delete, incident by hand) | each change is judged on what is committed, and waits for a change in progress | one query more per change; the row is locked until the change commits, so the tick's claim (`SKIP LOCKED`) skips that monitor for that instant and takes it at the next tick, as it already does while a plain `UPDATE` holds it |

The lock is `FOR NO KEY UPDATE`, where the design says `FOR SHARE` for opening an
incident: Django's ORM has no `FOR SHARE`, and `FOR NO KEY UPDATE` keeps a
concurrent publish waiting just the same, while inserting the monitor's checks
and incidents, whose foreign key takes `FOR KEY SHARE`, never waits for it. What
it costs: two incidents opened by hand on one monitor at the same moment wait for
each other, as they already do on `uq_one_open_incident_per_kind`; and a check
finishing during a change waits for it to commit before it records
`last_checked_at`, a few milliseconds.

Check now re-reads nothing and takes no lock: the probe can take `timeout_s`, up
to 30 seconds, and a lock held that long would keep every change to the monitor
waiting. It is judged on the team the view read; checking a monitor that was
moved to another team a moment before changes nothing about the monitor.

The contact of a new monitor: `require_active_member` now answers the membership
it checked, with its user and organization, in the same one query, and the new
monitor's answer shows its contact without another query.

**Deviations from the design.** The lock above. Nothing else.

**When to revisit**, besides the signals above: a change that takes more than a
moment while it holds the monitor's row (a write that calls out, say) would delay
that monitor's check by one tick each time; then lock later, or re-read without a
lock and compare before the `UPDATE`.

## Amended 2026-12-03: changes to teams, and moving a monitor

"Team leads and team members", its first part ([ADR 0034](0034-teams.md)), adds
four changing routes: `POST /teams/`, `PATCH` and `DELETE /teams/<id>/`, and `PUT
/monitors/<id>/team/`. Each is held to its action in its service, as the Decision
above says of team services, and each answers in the order a change to a monitor
does: 404 for a team or monitor that is not in this organization, 400 for an
invalid body (an unknown `team_id` included), then the role's 403. The published
contract, `config/api_description.py`, now says so of teams too.

Where the role is checked, for organization actions on things every member reads:

| Option | Gives | Costs |
| --- | --- | --- |
| In the view's permission class, `Allows(action)`, before anything else (the design, 4.4: "creating a team, inviting, moving a monitor") | the pattern of invites and the member list; a refused caller costs no query | `PUT /monitors/<id>/team/` would break the contract already published for changes on a monitor (a member in no team would get 403 for a monitor id that does not exist); two orders inside one organization, by a rule no client can see |
| **In each service, after the lookup and the body** (chosen, agreed on 2026-12-03) | one order for every change on a monitor or a team; the check is bound to the write, so a view cannot skip it | a member who may not act learns first that the body is invalid or the id unknown; both are things they can read anyway |

The 403 comes first only where the thing itself is not every member's to read:
the organization's people (the member list, invites, promoting and demoting),
whose ids and bodies a member must not be able to probe. Deleting a team also
reads the caller's role again under the organization's lock, as the changes to
people do.

**Deviation from the design.** Section 4.4 says organization actions use the
view's `Allows(action)`; for these four routes the service checks instead, for the
reason above. The design's rule that every write service checks its own action
holds.

**When to revisit**: a team or a monitor becomes unreadable to some members (the
per-team "members only" switch above): its changes then answer 404 before
anything else for those members, as unseen monitors did before this ADR, and the
order is decided again for that case.

## Amended 2026-12-03: a team's people, and probing for members by email

"Team leads and team members", its second part ([ADR 0034](0034-teams.md), its
second amendment of this date), adds three changing routes:
`POST /teams/<id>/members/`, and `PATCH` and `DELETE
/teams/<id>/members/<membership id>/`. Each is held to its action in its
service. `PATCH` and `DELETE` answer in the order above: 404 for a team that is
not here or a membership that is not in it (the roster that shows those ids is
every member's to read), 400 for an invalid body, then the role's 403.

`POST` names the person by email, and whether an email belongs to a member of the
organization is the member list's knowledge, the owner's and admins'. Answered
before the role, an unknown email's 400 would let any member, one in no team
included, test emails one at a time: a 400 for a stranger, a 403 for a member.
So on this route the order is 404 for the team, 400 for the body's form (the
email's syntax, the role), the role's 403, then the 400 `No active member of this
organization has this email.`, then the 409 of someone already in the team. Only
a caller who may add learns it, as the design (4.5) accepts for a team's lead.
Agreed with the coordinator on 2026-12-03; the options and their costs are in
ADR 0034's amendment, and `config/api_description.py` says it.

The rule that decides it, written once: the 403 comes first wherever the answer
before it would tell a member something about the organization's people they
cannot read; elsewhere a 404 and a 400 come first.

**When to revisit**: the member list opened to every member: the email's 400 can
then come before the 403, as on every other change. A per-team "members only" switch (above) makes rosters
unreadable to some, and the 404 for a membership not in the team is then decided
again for them.

## Amended 2026-12-10: how a lead names a monitor's contact

The contact routes ([ADR 0035](0035-roles-in-two-scopes.md), its amendment of this
date) let a team's lead set a monitor's contact. The answer is the monitor, with
the contact's email. Accepting any membership id from a lead would let a lead whose
organization role is member step through ids and read every active member's email,
the member list this ADR keeps for the owner and admins.

Options:
- **(a) A lead names others by email only.** By id, only themselves or `null`; any
  other id takes the organization role (new action `NAME_CONTACT_BY_ID`, owner and
  admin). Gives: a lead learns what adding someone to a team already tells them,
  whether an email is a member's. Costs: a lead who knows a membership id sends the
  email instead.
- **(b) Accept it** and say leads read the member list. Costs: `SEE_MEMBERS` no
  longer means what it says, and an API key with a lead's role inherits it.
- **(c) By id, only people the lead can already read** (a roster, a current
  contact). Costs: a new rule and its queries for little more than (a).

Chosen: (a), by the coordinator on 2026-12-10 after the security review. It holds on
`PUT /t/<slug>/monitors/<id>/contact/` and on `POST /t/<slug>/monitors/`. The 403 for
such an id comes before the id is looked up, so it says nothing about who is a
member.

**When to revisit**: the member list opened to every member, or a client that must
name contacts by id under a lead's role (a key used for provisioning). Then (b) or
(c) is decided again.

## Amended 2026-12-15: the second factor's 403 in the order of answers

An owner or admin whose session has not proven their second factor is refused with
403 `mfa_required` or `mfa_enrollment_required` where the role's 403 would come,
after it ([ADR 0035](0035-roles-in-two-scopes.md), amended the same day): after the
404 and the 400 on monitors and teams; first, before the body, on the
organization's people, keys and destinations. The invite routes are the exception:
their action is known only from the body or the invite (an admin's invite is the
owner's), so the role alone is checked before the body, and the factor's 403 comes
after the body's 400 and the invite's 404, with the role of that invite
([ADR 0056](0056-mfa.md), D7). On an action that also needs a
recent password, it comes before `reauth_required`. Reads every member makes are
unchanged; the people, keys and destinations an owner or admin alone reads are
refused to them too until the session is proven.
