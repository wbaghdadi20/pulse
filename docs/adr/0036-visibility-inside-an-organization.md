# 36. Who reads what inside an organization, and how every change is held to its action

- Status: accepted, 2026-12-02. Decided by the owner; open to the reviewer's
  comments in this pull request. Not built: the pull requests that build it ("No
  credentials in monitor URLs", "Roles and who may do what") record what was
  built there. Who reads what is question Q2 of the design, decided on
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
