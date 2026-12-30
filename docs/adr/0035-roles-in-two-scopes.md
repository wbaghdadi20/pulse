# 35. Roles in two scopes: the organization and the team

- Status: accepted, 2026-12-02. Decided by the owner; open to the reviewer's
  comments in this pull request. Built, amended 2026-12-02 three times: the
  organization roles, one owner per organization, and the role table with its
  `Actor`; then the table applied to every monitor write, publishing and the
  public page, and the seed; then the maintenance limits (below). Amended
  2026-12-03: the owner's own actions on people, with invites; then the team
  actions of creating, renaming and deleting teams and moving monitors, each
  checked in its service (below); then the routes that manage a team's people
  (below). 2026-12-10: the key constructor and `KEY_RULES`, as planned (in
  the Decision). 2026-12-15: an owner or admin acts only from a session that
  proved their second factor (below, and [ADR 0056](0056-mfa.md)). 2026-12-26:
  which actions need a recent password, stated in the policy (below). The shape, two
  scopes (option A below), was decided by the project owner on 2026-12-01
  (question Q1 of the design); what a member in no team, a team member and a
  lead may do on 2026-12-02 (question Q6). A review of the open choices the
  same day added: only the owner and admins change a monitor that is in no
  team (question Q3), and maintenance is capped at 92 days for everyone
  (question Q10). The reviewer's review the same day changed no decision and
  settled four details: a team member's 24 hours count from the window's start,
  the public page lists only incidents opened while a monitor was public, the
  `Actor` does not assume a membership (for API keys), and a team may be left
  with no lead.
- Takes the place of ADR 0031, "Three roles, and one table of who may do what",
  which is on the parked branch `feat/roles` (closed PR #43) and was never
  merged. What it decided and still holds is kept below; what changes is said.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 3.1, 4.1 and 4.3 to 4.6. Teams: [ADR 0034](0034-teams.md). Who sees
  what: [ADR 0036](0036-visibility-inside-an-organization.md).

## Context

Today every membership is an owner: `memberships.role` has one value, `owner`.
Through the API an organization has one person, who signed it up; only the
load-test seed puts several owners in one. Decided on 2026-12-01:

- A new role, team lead. The order of power: **owner > admin > team lead >
  member**.
- A person can be in several teams of one organization, with a part in each,
  and in several organizations.

Earlier decisions that still hold: one owner per organization; admins equal to
each other; only the owner makes or unmakes admins; the role is read from the
database on every request; 403 for an action the role does not allow.

The project owner and the mentor had agreed that teams exist, not how the tables
are shaped. The project owner had sketched the data as "membership =
(organization, team) instead of just organization"; the comparison below is the
one the two-scope answer was given on. Example for the rest of this record: in
Acme, Alice is the owner, Bob an admin in no team, Erin leads ERP, Dan is a
member of ERP and leads Payroll, Carol is a member of Acme in no team.

## Options

The shape of a membership (question Q1, decided 2026-12-01):

| Option | Gives | Costs |
| --- | --- | --- |
| **A. Two scopes: the membership keeps an organization role (owner, admin, member), and a team membership has a team role (lead, member)** (chosen) | every rule and query that exists stays: one membership per person per organization, one row from authentication. A person joins any number of teams with a role in each. Owners and admins need no team. A team role never contradicts an organization role: they answer different questions | two places to read a person's powers, so one function combines them. The ladder becomes "owner > admin > (lead > member, inside a team)", which takes a sentence to explain |
| B. One membership per (person, organization, team), one role on the ladder owner > admin > lead > member; the team empty for owners and admins (the project owner's sketch) | one table, one role per row; the ladder read literally | Dan, in ERP and Payroll, holds two Acme memberships that can carry different organization roles: which one applies to "invite a member"? `uq_membership_user_organization` goes, and its replacement on (person, organization, team) needs `NULLS NOT DISTINCT` or two indexes. Everything that asks for "the caller's membership here" gets several rows: the authentication query (`orgs.members.active_membership`, which also checks the session), `IsMember`, `current_membership`, `GET /me/organizations`, invites, removal, and the monitor's contact, which would point at one of a person's rows for no reason. A `public` table would reference a team in a tenant schema, or teams would move to `public` (ADR 0034) |
| C. One ladder on the membership (owner, admin, lead, member), team rows without a role | the four words are one column | a lead is a lead of every team they are in: Dan cannot lead Payroll and be a plain member of ERP. Making someone lead of one team changes an organization-wide role. Ends up needing A's team role as soon as two teams exist |

What a team member may change (question Q6, decided 2026-12-02):

| Option | Gives | Costs |
| --- | --- | --- |
| **A team member creates and changes the team's monitors (their thresholds and expected status included), checks now, opens an incident by hand on one that is not public, sets maintenance for up to 24 hours and, once built, acknowledges incidents** (chosen) | the people who run a service set up and operate its monitoring without asking; the person on call can act at night | every member of a team can change every monitor of it (each change in the audit log, once recording is built) |
| A team member reads only; the lead reads and changes (the project owner's earlier lean, with team-scoped reading) | changes go through one person per team, who answers for them | the lead does every change for the team, or there are many leads; engineers on call cannot adjust a monitor at night |

Whether a person who joins an organization starts in a team (Q6, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| **In no team until a lead or an admin adds them; meanwhile they read everything and change nothing** (chosen) | nobody can change monitors of a team they were not put in; a newcomer can look around and see what to ask for; a viewer's behaviour without a viewer role | two steps to onboard (invite, then add to a team); in an organization with no team yet, a new member changes nothing until an admin creates one and adds them |
| Every new member joins a default team | one step | the default team becomes a catch-all, where everyone may change everything, once an organization has several teams. Inviting straight into a named team is the better fix, and is deferred |
| A member in no team sees nothing | least privilege | consistent only with team-scoped reading, which ADR 0036 did not take; a newcomer cannot see what to ask for |

Who may delete a team's monitors, change the text the public status page shows,
set the team's defaults, choose a monitor's alert destinations, and add or remove
the team's members (Q6, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| Any member of the team, as members delete their own monitors today (Datadog and Checkly bundle deleting with editing) | fewer steps | anyone in a team can switch off the team's monitoring, write on the organization's public page (a monitor's name, an incident's cause), change every monitor's threshold at once, send incident data to any URL, or grant changes to anyone. ADR 0031 left the public page open |
| **The lead, admins and the owner** (chosen) | each of these reaches beyond one monitor's daily work, or cannot be undone yet, and becomes the lead's call | a member asks the lead; until soft delete makes a deleted monitor restorable, even a monitor a member created |

Who may change a monitor that is in no team, an organization-level monitor (Q3, decided 2026-12-02 with the optional team, ADR 0034):

| Option | Gives | Costs |
| --- | --- | --- |
| **The owner and admins; every member reads it** (chosen) | the rule the role table already gives a team action checked without a team: `require` falls back to the organization table, so no new code; a team that wants to run a shared monitor asks for it to be moved, which keeps monitors from piling up at organization level | a team member on call cannot adjust an organization-level monitor at night; an admin does it, or moves it into the team |
| Every member of the organization | nobody waits for an admin | anyone, a member in no team included, could change or silence the website's monitor; "a member in no team changes nothing" would no longer hold |
| Every team's lead | leads share the load | which lead answers for it is unclear, and a lead's powers would no longer stop at the edge of their team |

How far ahead maintenance may be set (Q6 decided that a team member's is limited in time; the value, 24 hours, is an engineering choice taken from the research's example; the 92-day cap for everyone was added by the review of open choices, Q10):

| Option | Gives | Costs |
| --- | --- | --- |
| No limit, as today | fewer steps | anyone who may change a monitor can set `maintenance_until` years ahead, silencing it as surely as deleting it, which members may not do; a mistyped year silences it too |
| **Up to 24 hours from the window's start for a team member; further for a lead, an admin or the owner; at most 92 days ahead for everyone** (chosen) | a deploy or a night is covered without asking; a long silence needs the lead, also one built by moving the end forward every day; a team member may still shorten or end any window; a wrong year typed by anyone is refused; 92 days still allows a client's monitors to stay in maintenance for 91 days while they move to the client's organization (ADR 0036) | one column (`monitors.maintenance_started_at`), one comparison, one validator and one more action (`LONG_MAINTENANCE`); a weekend migration's window needs the lead |
| Up to 24 hours after each request (the first answer, changed after the reviewer's review) | no column | a team member renews the window every day and keeps a monitor silent for good without ever asking a lead, so the signal "members ask leads to extend maintenance" could never fire; a member could end a lead's long window but not shorten it |
| 12 hours for a team member | a shorter silence | misses an overnight batch |
| 72 hours for a team member | covers a weekend | lets a member hide a weekend of failures |
| One limit for everyone (24 hours) | no silence longer than a day | blocks a planned long window even for the lead |

The 24-hour limit guards against mistakes, not abuse. A team member can silence a monitor in other ways the role allows: end the window and open another (two audit entries minutes apart), point `url` at something that always answers, set `interval_s` to a day (an incident then takes three days to open), or expect `5xx`. The real guards are the audit trail (who changed `maintenance_until`, from what to what) and visibility: the public page shows `maintenance` ([ADR 0038](0038-slow-responses-and-status-codes.md)) and `?in_maintenance=true` lists every monitor in it.

Engineering choices:

| Who makes leads | Gives | Costs |
| --- | --- | --- |
| A lead, for their own team | teams run themselves | any lead can make more leads, who can make more: nobody above chooses them. ADR 0031 refused the same shape for admins |
| **Admins and the owner** (chosen) | the people with power over a team are chosen one level up, as admins are by the owner | an admin is needed to add a second lead |

| How a lead names the person to add | Gives | Costs |
| --- | --- | --- |
| By membership id, from the organization's member list | the id style of the rest of the API | leads would need the member list, which the invites work gives to the owner and admins only |
| **By email** (chosen) | no member list needed; the answer says plainly when no active member has that email | a lead learns whether an email belongs to a member of the organization |

| A team left with no lead (when its last lead leaves or is demoted) | Gives | Costs |
| --- | --- | --- |
| **Allowed; the owner and admins act for it** (chosen) | nothing new: every team starts with no lead until an admin names one, and the owner and admins hold every lead power; removing or deactivating a person who is a team's last lead, which cannot wait, is never refused | the team's lead-only work waits for an admin until a new lead is named; `"leads": []` in the team list is the only sign |
| The last lead cannot leave or be demoted (409), as for the one owner | every team keeps someone in charge | removal from the organization and deactivation need an exception; a team would need its first lead when it is created |
| Allowed, with a count of teams with no lead in the organization summary | admins see it | a field nobody has asked for yet |

| A read-only role | Gives | Costs |
| --- | --- | --- |
| A fourth organization role, `viewer`, now | the role tools give to client staff and stakeholders | a fourth value in every rule, for people nobody has asked to invite |
| **None now** (chosen): an organization member in no team changes nothing but their own personal settings | the same effect with nothing new | if organization members gain organization-wide powers later, a real viewer becomes the way to withhold them |

Kept from ADR 0031, with its reasons: only the owner makes admins (any admin
could otherwise make a new admin in two steps); the rule lives in one function
over one mapping, `orgs/policy.py`, not in comparisons spread over views (one
forgotten comparison is a hole) nor in Django's per-user permissions (not per
organization, and rows to keep in sync); the role is read from the membership
with the token's session on every request, not from a claim in the token (a
demoted admin would keep their power for 15 minutes).

## Decision

Decided by the project owner (Q1, Q6; Q3 and Q10 after the review of open
choices) and engineering choices:

- **Two scopes.** `memberships.role` is `owner`, `admin` or `member`
  (`ck_membership_role`). One owner per organization:
  `uq_membership_one_owner`, a partial unique index on `(organization_id)` where
  `role = 'owner'`; the services keep at least one. Existing rows keep `owner`.
  `team_members.role` is `lead` or `member` (`ck_team_member_role`, ADR 0034).

  > Replaced on 2026-12-14 by [ADR 0049](0049-closed-signup-and-operator-created-organizations.md):
  > an organization the operator created has no owner until someone accepts its invitation.
- **The owner** may do everything. **Admins** may do everything but the owner's
  own actions (inviting, promoting, demoting or removing an admin, transferring
  ownership, deleting or restoring the organization), in every team, without
  being in it. Only owners and admins create and delete teams, make or unmake
  leads, move a monitor between teams, invite and remove members, and manage
  the organization's destinations. A **lead** may, in their team, rename it and
  set its defaults, and add and remove its members (not its leads). Powers add
  up across teams: Dan has a lead's powers in Payroll and a member's in ERP.
- **`orgs/policy.py` holds the whole table**: each action has a scope
  (organization or team); `ORGANIZATION_TABLE` maps an organization role to its
  actions and `TEAM_TABLE` a team role to its team actions. An `Actor` holds an
  organization role (none for a team key), team roles (a person's read when
  first needed; a team key's one team), and who acts, a membership or a key
  ([ADR 0039](0039-limits-as-data-and-api-keys.md)); `allows()` decides by the
  roles, and for a key then applies `KEY_RULES`, which refuses what no key may
  do, so a key is allowed at most what a person with the same roles is. The
  shape is settled here, before keys exist, so keys add a constructor and their
  rules, not a new shape. (2026-12-10: built so by "API keys for scripts":
  `Actor.of_key`, `KeyKind` and `KEY_RULES`, with no other change to the shape;
  `allows()` refuses an action of `KEY_NEVER` to a key before it reads any role,
  and `require()` raises `KeyNotAllowed`, 403 `key_not_allowed`, for it before
  `RoleNotAllowed`.)
  `allows(actor, action, team_id)` asks the organization table first, then,
  for a team action on a known team, the caller's role in that team.
  `require(...)` raises `RoleNotAllowed`, a `ForbiddenError` with code
  `role_not_allowed`, which the central handler maps to 403. For a member, a
  team action checked without its team falls back to the organization table and
  so is refused, never allowed by mistake. `orgs.permissions.Allows(action)` is
  the DRF permission class for an organization action. The design lists every
  action with its scope (4.4).
- **Every write service checks its own action** (ADR 0036): the action is bound
  to the operation inside the service, so a view can neither skip it nor name
  the wrong one; a per-role test is built from the map of routes to actions.
- **Publishing is one action**, `PUBLISH_MONITOR`: making a monitor public or
  private, renaming a public one, opening an incident by hand on a public one,
  every change to the text the public page shows. A lead's or above (Q6). The
  page lists only the incidents opened while a monitor was public
  (`monitors.public_since`, set when it becomes public), so a cause a team member
  typed while it was private never reaches the page when a lead publishes it.
  Two other fixes were set aside: a lead for every cause typed by hand takes
  from team members a power Q6 gave them; clearing typed causes on publishing
  deletes the team's own record and needs a mark incidents do not have.
- **What each role may do on a team's monitors** (Q6):
  - an organization member in no team reads everything and changes nothing but
    their own personal destinations and stepping down as a monitor's contact;
  - a team member creates and changes the team's monitors (their latency
    threshold and expected status included), checks now, opens an incident by
    hand on one that is not public, sets `maintenance_until` up to 24 hours after
    the window's start (`MEMBER_MAINTENANCE_LIMIT`, a constant in
    `orgs/policy.py`), shortens or ends any window and, once acknowledging is
    built, acknowledges the team's incidents (`ACKNOWLEDGE_INCIDENT`, added by
    that work);
  - a lead, an admin or the owner also deletes and publishes the team's
    monitors, sets their contact (`SET_CONTACT`, ADR 0034), changes
    `maintenance_until` to a time further from the window's start (the action
    `LONG_MAINTENANCE`), sets the team's defaults, chooses
    a monitor's alert destinations and tests them
    (`MANAGE_MONITOR_DESTINATIONS`, added by "Personal and monitor
    destinations"), and adds or removes the team's members, not its leads.
- **A monitor in no team is the organization's** (Q3, ADR 0034): every action on
  it is checked with no team, so the organization table decides. The owner and
  admins create, change, publish, delete and move it, set its contact and its
  maintenance; every member reads it; a lead or a team member gets 403 on a
  change, as a member in no team does.
- **Maintenance has two limits** (Q6, Q10): `monitors.maintenance_started_at`
  is set to the request's time by a write that opens a window (no window open
  before it) and kept while the window is open; a new `maintenance_until` later
  than both the current end and 24 hours after that start needs
  `LONG_MAINTENANCE`; one more than 92 days after the request
  (`MAX_MAINTENANCE`, a constant next to `MEMBER_MAINTENANCE_LIMIT`) is refused
  for everyone, 400 on `maintenance_until`. So shortening a window, sending
  back the stored value and ending maintenance (`null`) need nothing more than
  changing the monitor, and moving the end forward every day stops at 24 hours
  from the start. Answers show `maintenance_started_at`, read-only; it also
  tells incidents opened before a window from those opened during it
  ([ADR 0037](0037-check-outcomes-and-expected-status.md)). Every
  change of `maintenance_until` is audited with the window's start and its old
  and new end (built, [ADR 0044](0044-audit-log.md)).
- **A team may be left with no lead**: the owner and admins act for it (the
  options above).
- **Leads are made by admins and the owner. A lead adds a member by email**, as
  `{"email", "role": "member"}`.
- **Invites give an organization role only**; joining a team is a second step.
- **The caller's team roles** are read with one indexed query on
  `team_members.membership_id` the first time a request needs them, and kept on
  the request. Owners, admins and reads never need them.
- **Inside a transaction that changes people** (invites, roles, team
  memberships, removal), the caller's roles and the target's are read again
  after the organization's row lock, so a role changed in between is caught.
  Monitor writes read the role once.

Why, in plain words. Two scopes (Q1): they keep what authentication, sessions
and invites already rely on, and the ladder still holds as an order of power.
Dan leads Payroll and is a plain member of ERP: under A that is two rows of the
team table and one Acme membership; under C it cannot be said; under B Dan has
two Acme memberships, and nothing says which one answers "may Dan invite
someone?".

What each role may do (Q6): everyday work on one monitor stays with the people
who run the service; whatever reaches beyond one monitor, or cannot be undone
yet, is the lead's call. Deleting removes the team's coverage and is not
restorable yet; publishing writes on the public page; a team default changes
every monitor of the team; a destination decides who is woken up and sends
incident data to a URL; team membership grants changes; a maintenance years
ahead is a delete that keeps the row. Example: Carol, once added to ERP as a
member, deploys at 22:00. She sets maintenance for 30 minutes, checks `erp-login`
now after the deploy, and raises `erp-report`'s threshold to 1,500 ms because
that report is slow by nature: all 200. Deleting `erp-login`, making it public,
or a maintenance of three days answers 403 `role_not_allowed` for her and 200
for Erin, who leads ERP. A member in no team reads everything and changes nothing, so
Carol, before she was added, could read ERP's breakdown and see what to ask
Erin for, without being able to change it.

The rows of `TEAM_TABLE` are the decision; another answer later is a change to
those rows and the tests written from them, not to the shape.

What changes from ADR 0031: the table gains a team scope; visibility is no
longer by role but by ADR 0036 (0031 gave owners and admins every monitor and
members their own); its open point, a member writing on the public page, becomes
the action `PUBLISH_MONITOR`, a lead's or above; its `PATCH /t/<slug>/` for
allowed origins is gone with the origin list (2026-11-25,
[ADR 0027](0027-cors-for-the-status-api.md)).

## Consequences

- One membership per person per organization stays, and so do the
  authentication query, `IsMember`, `GET /me/organizations` and the monitor's
  contact.
- A role change applies from the next request; nothing is cached across
  requests.
- `tests/orgs/test_policy.py` writes the table out a second time, one test per
  cell (organization role × the caller's role in the team, if any × action), and
  a test fails when an action has no scope.
- A member changes nothing until added to a team; in an organization with no
  team yet, only the owner and admins change monitors. A member no longer
  deletes a monitor they created; the lead does.
- A team member cannot change an organization-level monitor, even on call; an
  admin does, or moves it into the team.
- A team member's `maintenance_until` more than 24 hours after the window's
  start answers 403, however the window was renewed; a lead, an admin or the
  owner sets it. A team member may still shorten or end a lead's window. Nobody
  sets one more than 92 days ahead (400).
- The public page no longer lists incidents from before a monitor was last
  made public; one still open still sets its state.
- The maintenance limit stops mistakes, not a member set on silencing a
  monitor: ending a window and opening another, or changing its URL, its
  interval or its expected status, does the same within the role. The audit trail and the public `maintenance` state are what
  make such a silence visible.
- An admin is needed to add a second lead to a team.
- A lead can tell whether an email belongs to a member of their organization.
- Postgres enforces the role values and one owner, not the table: nothing in the
  database stops code from writing `admin` where `member` was meant.
- A load-test database seeded before roles has 50 owners in one organization;
  the one-owner index cannot be built there, and it is seeded again.

## When to revisit

- **A client's staff log in**, to the client's own organization (ADR 0036), and
  some of them should only look: a `viewer` organization role, which then also
  withholds personal destinations.
- **Leads ask for co-leads often**: once audit recording exists, more than one
  "make lead" by an admin a week in an organization, at a lead's request; before
  that, the request itself. One row of `TEAM_TABLE` lets a lead make leads of
  their team.
- **"Everyone must be in exactly one team"**: a rule over A ("an organization
  member is in at least one team"), not a change of shape to B.
- **New people are added to a team right after joining, most of the time**
  (from the audit log, once it exists): invites name a team.
- **Soft-deleted monitors can be restored** ("Soft-deleted monitors" is built):
  open deleting to team members, one row of `TEAM_TABLE`.
- **Team members ask leads to extend maintenance more than once a week** (from
  the audit log, once it exists): raise the 24 hours, or make it a setting.
- **A team member ends a window and opens another within 10 minutes**, more
  than once a month (from the audit log): limit a member's maintenance per
  monitor per day rather than per window.
- **Admins do lead-only work in a team with no lead more than once a week**
  (from the audit log): the organization summary counts teams with no lead.
- **A team member silences monitors by other means**: from the audit log, a
  member changing a monitor's `url`, `interval_s` or expected status and
  changing it back within a day, more than once a month. Then those fields join
  the lead's actions, or such changes notify the lead.
- **Pausing a monitor (no checks) is built**: lower the 92-day cap to 30 days,
  since long windows were for moves that a pause then serves.
- **Leads ask admins for alert routes often**: a team layer of destinations,
  managed by leads.
- **A lead asks "who changed my team's monitor"**: leads read their team's
  audit entries.

## Amended 2026-12-02: the roles and the role table, built

The first part of "Roles and who may do what". Nothing calls the table yet
outside its tests: every membership made through the API is still an owner (by
sign-up), and the monitor routes still reach a monitor through its contact until
the second part applies the table to them.

**Built.**

- `memberships.role` is `owner`, `admin` or `member` (`ck_membership_role`),
  defined once as `orgs.models.MembershipRole`, which `RoleEnum` in the API
  schema lists; `Membership.Role` names the same class. At most one owner per
  organization: `uq_membership_one_owner`, a partial unique index on
  `(organization_id)` where `role = 'owner'` (`orgs.0007_membership_roles`).
  Existing memberships stay owners.
- `orgs/policy.py`: `Action`, fifteen actions, each with its `Scope` in
  `SCOPE`; `ORGANIZATION_TABLE` (owner and admin: every action; member: none)
  and `TEAM_TABLE` (lead: the team's actions; member: creating, changing and
  checking monitors and opening an incident by hand). `allows(actor, action,
  team_id)` asks the organization role first, then, for a team action on a known
  team, the actor's role in that team; `require` raises `RoleNotAllowed`, 403
  `{"detail": "Your role does not allow this.", "code": "role_not_allowed"}`.
- `Actor(organization_role, team_roles, membership_id, key_id)`, exactly one of
  the last two set; `Actor.of(membership)` builds a person's, and
  `orgs.permissions.current_actor(request)` the caller's. `Allows(action)` is
  the DRF permission of an organization action; in `sensitive(Allows(...))` a
  role that may not act gets its 403 before a recent password is asked for.
- Tests: `tests/orgs/test_policy.py` writes the table out again and checks
  each of its 135 cells (organization role × lead, member or not in the team ×
  action) and each action with no team; `tests/orgs/test_membership_roles.py`
  the two database rules; `owner_problems()` (exactly one owner, whose account
  exists) after sign-up and the seed.

**Choices made while building it.**

When a person's team roles are read:

| Option | Gives | Costs |
| --- | --- | --- |
| With the membership, at authentication | the roles are there before any check | a query on every request, reads and owners' requests included, for roles most requests never ask for |
| At each `allows()` call | nothing kept between calls | a write that checks two actions (`CHANGE_MONITOR`, then `PUBLISH_MONITOR`) reads them twice |
| **Once per `Actor`, when an action first needs them** (chosen) | one indexed query on `team_members.membership_id`, only for a member's team action; owners and admins never read them, since the organization table already allows them everything | the read happens in the schema the connection is in at that moment: an `Actor` must be used inside the request's organization, as every service is |

The `Actor` is built by the view, once per request, and handed to the
services; nothing caches it on the request object, since a request that needs
an organization action (`Allows`) never reads team roles, so a second `Actor`
there costs nothing.

An `Actor` does not record its organization: its roles mean something only in
the schema of the request that built it. Over HTTP each request is one schema,
and the system paths (the scheduled check, the incident rules, tasks) take no
`Actor`. Recording the schema in the `Actor` and refusing in `allows()` when the
connection is elsewhere would cost a field every `Actor` carries, for a misuse
no code path makes; the signal to add it is below.

Where the role values live:

| Option | Gives | Costs |
| --- | --- | --- |
| A class inside `Membership`, as `Role` was | no new name | the model's `Meta` cannot see it, and the two constraints are built from it |
| **A module-level `MembershipRole`, with `Membership.Role` naming it** (chosen; the design's name) | the constraints and the API schema read the one definition; code that wrote `Membership.Role` keeps working | two names for one class |

What the table holds now: only the fifteen actions of the design (4.4). The
owner's own actions (inviting or promoting an admin, transferring ownership,
deleting the organization) come with the work that builds them, starting with
"Invites and role changes"; until then the owner and admin rows of
`ORGANIZATION_TABLE` are the same.

The refusal's text is the design's, "Your role does not allow this.", not ADR
0031's "Your role in this organization does not allow this.": a team role can
be the one that refuses.

**Deviations from the design.** The design (4.4) keeps a person's team roles "on
the request"; they are kept on the `Actor` the view builds once per request, which
lives as long as the request and reads them once (above).

**When to revisit**, besides the signals above: a request that needs team roles
twice in two `Actor`s (a team action checked in a permission class as well as in
its service): keep the `Actor` on the request. A task or a command that acts
for a person in several organizations: record the schema in the `Actor`, and
refuse in `allows()` elsewhere. The load-test database seeded
before roles cannot be migrated (50 owners in one organization) and is seeded
again (LOADTEST.md); a deployed database with two owners in one organization,
which no code path creates, would stop `migrate_all` the same way, and then
needs a start-up check that names them before the index (design 3.7, step 2).

## Amended 2026-12-02: who changes a monitor, and the public page, built

The second part of "Roles and who may do what". How every change is held to its
action, and what that answers: [ADR 0036](0036-visibility-inside-an-organization.md),
its amendment of the same day.

**Built.**

- **On a team's monitor** a team member creates, changes (every field but
  `is_public`, and the name while it is public), checks now, and opens an
  incident by hand on one that is not public; the team's lead also deletes,
  publishes, unpublishes, renames a public one and opens an incident by hand on a
  public one; the owner and admins do all of it on every monitor. **A monitor in
  no team** is checked with no team, so only the owner and admins change it. **A
  member in no team** reads and changes nothing.
- **Publishing** is `PUBLISH_MONITOR`: making a monitor public or private,
  renaming a public one, creating one public, and opening an incident by hand on a
  public one.
- **`monitors.public_since`**, set to the time of the write that makes a monitor
  public and cleared by the one that makes it private
  (`monitors.0021_monitor_public_since`; a public monitor's is its `created_at`,
  or its oldest incident's `opened_at` if that is older, so the page lists the
  same incidents as before), the two kept together by `ck_monitor_public_since`
  for every writer. The status page lists a monitor's incidents opened since; one
  opened before and still open still makes it `down`. Opening an incident by hand
  locks the monitor's row first, so a lead publishing it at that moment waits, and
  the incident is older than `public_since`; a monitor published first refuses a
  team member's incident.
- **`make seed`** (design, Q9): in `acme`, besides `owner@acme.test`,
  `admin@acme.test` (admin), `lead@acme.test` (lead of ERP), `dev@acme.test`
  (member of ERP) and `member@acme.test` (in no team), each with the password
  `acme <name> demo passphrase`; `shop` and `shop deep` public and in no team;
  `flaky` (`http://flaky:8000/`) private, in ERP, created by `dev@acme.test`, its
  contact. `globex` keeps its owner only.
- Tests: `tests/monitors/test_monitors_of_another_team.py` (reads for everyone,
  403 outside the team, 404 and 400 first), `tests/orgs/test_route_actions.py`
  (every use of every changing route, per caller), `tests/monitors/test_public_since.py`
  (the page, the migration, and the two races on two connections),
  `tests/orgs/test_seed.py` (the accounts, ERP, `flaky`, and what each account
  gets).

**Not built yet: the maintenance limits.** A team member's `maintenance_until` at
most 24 hours after the window's start (`MEMBER_MAINTENANCE_LIMIT`), further for
`LONG_MAINTENANCE`, and 92 days at most for everyone (`MAX_MAINTENANCE`). The
first two count from `monitors.maintenance_started_at`, which "A check's outcome"
added with the rule that sets it; the next pull request builds them on it, so that
two pull requests never both added the column. The 92-day cap needs no column,
and comes with them all the same, so that the maintenance rules, their tests and
their API text arrive in one change. Until then any team member may set
`maintenance_until` as far ahead as before.

**Choices made while building it.**

The time `public_since` takes:

| Option | Gives | Costs |
| --- | --- | --- |
| The database's `now()` in the `UPDATE` | one clock for every process | `now()` is the transaction's start, before the lock was waited for: an incident committed while the publish waited could look newer than `public_since` |
| The process's clock, read after the row lock is granted | no query | an incident's `opened_at` is its own process's clock: on several API hosts, the order holds only while their clocks differ by less than the time between the incident's commit and the lock's grant, a few milliseconds |
| **The database's `clock_timestamp()`, read after the row lock is granted, for `public_since` and for an incident opened by hand** (chosen) | one clock for both, whatever host each request runs on: an incident opened while the member held the lock is older than `public_since` | one query more when a monitor is made public and when an incident is opened by hand; incidents the checks open keep the worker's clock, but their cause is Pulse's own text |

Amended 2026-12-15 ([ADR 0055](0055-reliability-reporting.md)): incidents the checks open take the
database's `clock_timestamp()` after the row lock too, so a team move and an incident are dated on one clock; an
incident is resolved, and a maintenance window started, on the same clock, so neither falls before an opening.

Where the seed's team comes from: written through the ORM, since no service
creates a team or adds a person to one yet ("Team leads and team members"); the
seed's monitors go through `create_monitor` with their creator's `Actor`, as a
request's would.

What a lead publishes is the monitor as it stands when the publish commits: a
team member who renamed it a moment before the lead's request had it renamed while
it was private, which a member may do, and the publish's answer shows the name.
A precondition on the publish (the name the lead expects, or an `If-Match`) was
set aside: one more thing for every client to send, for a name the lead sees in
the answer and can change at once.

**Deviations from the design.** The maintenance limits, which the design puts in
the same pull request, follow it (above).

**When to revisit**, besides the signals above: a lead says a monitor went public
under a name they had not seen (from the audit log, once it exists): a
precondition on publishing.

## Amended 2026-12-02: the maintenance limits, built

The last part of "Roles and who may do what", on `monitors.maintenance_started_at`,
which "A check's outcome" added with the rule that sets it (the change that opens
a window sets it to its time; one that moves the end of an open window keeps it).

**Built.**

- `MEMBER_MAINTENANCE_LIMIT` (24 hours) and `MAX_MAINTENANCE` (92 days) in
  `orgs/policy.py`.
- `update_monitor` asks `LONG_MAINTENANCE` on the monitor's team for a new
  `maintenance_until` later than both the open window's end and 24 hours after the
  window's start; with no window open, the window starts with the request, so the
  limit is 24 hours from now. It reads the window under the row lock it already
  takes (ADR 0036), so a window another request opened or moved meanwhile is the
  one judged. Shortening or ending any window, and sending the stored end back,
  need nothing more than `CHANGE_MONITOR`. `create_monitor` asks
  `LONG_MAINTENANCE` on the body's team for an end more than 24 hours ahead.
- An end more than 92 days after the request is refused for everyone by the
  serializer, 400 `{"maintenance_until": ["Maintenance can end at most 92 days
  from now."]}`, before any role is asked.
- Monitor answers show `maintenance_started_at`, read-only.
- Tests: `tests/monitors/test_maintenance_limits.py` (24 hours for a team member,
  a minute either side of 24 hours for a new window and a microsecond either side
  for an open one, three days for a lead, a minute either side of 92 days, 100
  days for nobody, renewing counted from the start, a lead's window shortened and ended by a team
  member, the stored end sent back, an ended window starting again, a create in
  maintenance); `tests/orgs/test_route_actions.py` gains 2 hours, 3 days and 100
  days ahead and a create 3 days ahead, for every caller.

**Choices made while building it.**

A window open with no start stored (one opened before "A check's outcome" whose
migration found it closed, or written by hand):

| Option | Gives | Costs |
| --- | --- | --- |
| **Count from the request, as for a new window** (chosen) | the same start `update_monitor` then stores (`_with_window_start` starts such a window now), so the limit and the stored start agree | a member gets a fresh 24 hours once, on such a window |
| Refuse any extension until a lead sets an end | no fresh 24 hours | a team member cannot extend a short window opened before the release |

One start for both: `_with_window_start` decides first whether the change opens a
window and stamps its start, and the limit is judged against that same stamp, or
the open window's stored start. A limit taken from its own clock would end a
created window a few milliseconds past 24 hours after the start it stores.

An end more than 92 days ahead that was stored before the cap existed, sent back
unchanged (a client that `PATCH`es a whole monitor back to rename it), answers 400
too: such a window can be shortened or ended, not repeated. Exempting the stored
value would have the serializer read the monitor; no such window exists outside
development databases, since the cap shipped with the limits.

**Deviations from the design.** The design's "sending back the stored value
unchanged needs nothing more" holds for `LONG_MAINTENANCE`, not for the 92-day
cap, for a value stored before it (above).

**When to revisit**: as above, from the audit log once it exists: members asking
leads to extend maintenance more than once a week; a window ended and reopened
within minutes more than once a month. A client refused for sending back an old
end beyond 92 days: exempt the stored value in the serializer.

## Amended 2026-12-03: the owner's own actions on people, built

"Invites and role changes" ([ADR 0040](0040-invites-without-email.md)) adds four
organization actions to `orgs/policy.py`, and with them the first difference
between the owner's row and the admins':

| Action | What it covers | Who |
| --- | --- | --- |
| `SEE_MEMBERS` | the member list and the pending invites | owner, admins |
| `INVITE_MEMBER` | inviting a member, revoking a member's invite | owner, admins |
| `INVITE_ADMIN` | inviting an admin, revoking an admin's invite | owner |
| `SET_ADMIN` | promoting a member, demoting an admin | owner |

`_OWNER_ONLY` holds the last two, and `ORGANIZATION_TABLE` gives admins every
action but those; no team role holds any of the four. Revoking an invite takes the
action of the role the invite gives, so whoever may make an invite may revoke it.
Why one action per power and not one per verb: [ADR 0040](0040-invites-without-email.md).

`members.require_again(caller, action)` reads the caller's membership again after
the organization's row lock and checks the action on an `Actor` built from it, as
the Decision above says of services that change people. The rows of
`tests/orgs/test_policy.py` grow by four, and `tests/orgs/test_route_actions.py`
calls the routes of organization actions once per kind of caller.

**When to revisit**: as in ADR 0040 for invites; and when the owner's next own
actions land (removing an admin, transferring ownership, deleting the
organization), they join `_OWNER_ONLY`.

## Amended 2026-12-03: creating, renaming and deleting teams, and moving monitors

"Team leads and team members", its first part ([ADR 0034](0034-teams.md), its
amendment of this date), uses four actions the table already held, adding none:
`CREATE_TEAM` and `DELETE_TEAM` (organization: the owner and admins),
`CHANGE_TEAM` (team: the owner, admins and the team's lead, renaming it) and
`MOVE_MONITOR` (organization: the owner and admins, whether the monitor goes into
a team or to organization level).

Where they are checked: in each service, `create_team`, `change_team`,
`delete_team` (again after the organization's lock, as a change to people) and
`move_monitor`, not in the view's `Allows(action)` as the design's section 4.4
names for organization actions. So a 404 and a 400 come before the 403 on these
routes, as on every change to a monitor; why, and the options:
[ADR 0036](0036-visibility-inside-an-organization.md), its amendment of this date.
`Allows` stays for the organization's people, whose 403 comes first.
`tests/orgs/test_route_actions.py` calls the four routes as each kind of caller.

**When to revisit**: as in ADR 0036's amendment of this date, where the choice of
where the action is checked is made with its options.

## Amended 2026-12-03: a team's people

"Team leads and team members", its second part ([ADR 0034](0034-teams.md), its
second amendment of this date), uses three actions the table already held,
adding none: `ADD_TEAM_MEMBER` and `REMOVE_TEAM_MEMBER` (team: the owner, admins
and the team's lead) and `SET_TEAM_LEAD` (organization: the owner and admins).

| Route | Action |
| --- | --- |
| `POST /teams/<id>/members/`, `"role": "member"` | `ADD_TEAM_MEMBER` on that team |
| `POST /teams/<id>/members/`, `"role": "lead"` | `SET_TEAM_LEAD` |
| `PATCH /teams/<id>/members/<membership id>/` | `SET_TEAM_LEAD`, in either direction, a lead's own role included |
| `DELETE /teams/<id>/members/<membership id>/` | none for the caller's own place (leaving); `REMOVE_TEAM_MEMBER` on that team for a member's; `SET_TEAM_LEAD` for a lead's |

Leaving is decided by who acts (`Actor.membership_id`), which the `Actor` holds
for "what concerns oneself", as the Decision above says; nothing compares roles
outside `orgs/policy.py`. Each service checks its action with the request's
membership before any lock, then again on the caller read under the
organization's row lock (`members.read_again`), after the team's row and the
person's place are locked, as the Decision says of services that change people.
A team may be left with no lead, as decided above: no check refuses it.

**When to revisit**: as above for co-leads (an admin needed for every second
lead) and for a team with no lead; and as ADR 0034's amendment for the lock.

## Amended 2026-12-10: a monitor's contact and the transfer of ownership, built

"Assign, release, transfer ownership" adds one organization action and uses one
the table already held:

| Action | What it covers | Who |
| --- | --- | --- |
| `SET_CONTACT` (team) | setting or clearing a monitor's contact; naming anyone but oneself, or nobody, as the contact of a monitor one creates | owner, admins, the lead of the monitor's team |
| `NAME_CONTACT_BY_ID` (organization) | naming anyone but oneself as a contact by membership id, on setting it or on creation (added after the security review, [ADR 0036](0036-visibility-inside-an-organization.md) amendment 2026-12-10) | owner, admins |
| `TRANSFER_OWNERSHIP` (organization) | handing the organization to another active admin | owner |

`TRANSFER_OWNERSHIP` joins `_OWNER_ONLY`, as the amendment of 2026-12-03 said the
owner's next actions would. It is checked in the view (`Allows`, then the recent
password), before the body, as every action on the organization's people is, and
again in the service under the organization's lock. When API keys land, it joins
`KEY_NEVER`; `SET_CONTACT` does not: a key holding a lead's or an admin's role
sets contacts as that role would.

What concerns oneself, decided by `Actor.membership_id` as leaving a team is:

- **Stepping down** needs no action: the caller is the monitor's contact, read
  again under the monitor's row lock. An actor with no membership (a key) is
  nobody's contact, so it never steps down; without that guard a key would "step
  down" from every monitor with no contact.
- **Creating with oneself as contact** needs only `CREATE_MONITOR`. The default
  is the caller's own membership; any other `contact_id`, `null` included, is
  setting the contact and needs `SET_CONTACT` on the target team, checked after
  `CREATE_MONITOR` and before the membership is looked up.

Options weighed while building it:

| Choice | Options | Taken, and its cost |
| --- | --- | --- |
| The request field | `contact`, taking an id and answering an object under one name; `contact_id`, written, beside `contact`, read | `contact_id`, as `team_id` beside `team`: one schema component per serializer stays valid; the ticket's text changes in two places |
| Clearing someone else's contact | its own action; `SET_CONTACT` | `SET_CONTACT`: clearing is setting to nobody, and a new action would be a second name for the same power |
| What the contact services lock | the monitor's row; the organization's row first, as changes to people | the monitor's row only (`FOR NO KEY UPDATE`): a contact change is a change to a monitor, and taking the organization's lock would make every contact change wait behind invites and transfers. The race with removing that person is closed since 2026-12-26: these services lock the contact's membership `FOR SHARE` before the monitor's row (ADR 0014, amended that day) |

**When to revisit**: teams asking that contacts be in the monitor's team (a share
of `monitor_contact_set` lines naming someone outside it that people complain
about); a handover the colleague must accept (people stepping down from monitors
handed to them without asking).

## Amended 2026-12-10: the audit trail, built

Every change of a monitor, its maintenance window included (the window's start,
its old and new end), of a team, a team's people, roles and the transfer of
ownership writes one audit entry in the organization's schema, in the change's
transaction, with who acted and with which organization and team role. The
signals named under "When to revisit" are read from `audit_events` with SQL
until ticket 60 serves them ([ADR 0044](0044-audit-log.md)).

## Amended 2026-12-14: an organization has no owner until it is claimed

An organization the operator creates has no member until its first owner accepts
the operator's invitation ([ADR 0049](0049-closed-signup-and-operator-created-organizations.md)).
The rule becomes: an organization with any membership has exactly one active owner;
one with no membership row at all is unclaimed. `uq_membership_one_owner` still
allows at most one; joining by the owner invitation makes the only one.
`tests/conftest.py` `owner_problems()` checks it that way.

## Amended 2026-12-15: a second factor before an owner or admin acts

The role table is unchanged. `Actor` gains `factor`, where a person's session stands
with their second factor (`orgs.policy.SecondFactor`: proven, not proven, none set
up); a key has none. `allows` and `require` refuse an owner or admin every action
their role allows, in a team they lead too, unless the session has proven the
factor: `MfaEnrollmentRequired` (403 `mfa_enrollment_required`) with none set up,
`MfaRequired` (403 `mfa_required`) with one not proven here. The role is asked
first, so a member is never told about a factor. A change to one's own place
(stepping down as a monitor's contact, leaving a team) needs no role, and the same
factor through `require_own_change`. Members, leads and keys are not asked. The
services that take the caller's membership take the session's factor with it
(`factor=`), from `orgs.permissions.current_factor`, and keep it when they read the
caller again under a lock. The owner's decision, 2026-12-15, is ADR 0056's Q2;
`MFA_ACTIONS`, the actions no team role holds, decide which roles keep a factor.

## Amended 2026-12-26: who removes whom

Two actions join the organization table, both refused to keys and both with a recent
password: `REMOVE_MEMBER`, the owner's and admins', and `REMOVE_ADMIN`, the owner's
alone, as making and unmaking an admin is. The first is asked before the membership is
read, the second once its role is known. Leaving needs no action: it is the caller's
own place, with the second factor an owner or admin owes (`require_own_change`). The
owner is removed by nobody. The rules and their options are ADR 0014's, amended the
same day.

An organization that is not deleted keeps exactly one active owner. A deleted one may
lose its owner to a deactivation; it can then not be restored (ADR 0061).

When to revisit: admins need to remove other admins (the owner is asked to do it often
enough to complain).

## Amended 2026-12-26: which actions need a recent password

Who may act is unchanged, and so is every answer. Which organization actions need
a password typed in the last 5 minutes ([ADR 0030](0030-sessions.md)) was written in
three ways: permission lists in views, comparisons in services, and part of the
API keys' list. It is now `RECENT_PASSWORD` in `orgs/policy.py`:

| Action | Uses that need it | Uses that need none |
| --- | --- | --- |
| `INVITE_ADMIN` | make, resend | revoke |
| `SET_ADMIN` | promote, demote | |
| `REMOVE_MEMBER`, `REMOVE_ADMIN` | remove | leaving, which is no action |
| `TRANSFER_OWNERSHIP` | transfer | |
| `DELETE_ORGANIZATION` | delete, by its owner leaving it alone too; restore | |
| `MANAGE_DESTINATIONS` | create, change the target, switch on, delete, restore, replace the secret ([ADR 0068](0068-secret-rotation.md)) | read, rename, switch off, ping, end a replaced secret early, retry a delivery |

A view names its use of the action (`ActionsByMethod.uses`); a service that learns it
from the body or a lookup calls `policy.require_recent_password`. An API key never
does an action of this list, since it has no password.

For an action in the list, naming a use it does not list raises `ValueError`, whether
or not the password is recent: a check that names the wrong use fails the first time
it runs, instead of letting everyone past. An action not in the list still passes, as
a member's invite goes through the same call as an admin's.

| Option | Gives | Costs |
| --- | --- | --- |
| **Each action with the uses that need it** (chosen) | the conditions are in the policy too; the role table does not change | a second name, `Use`, that call sites pass |
| A set of actions | the shortest | the conditions on invites and destinations stay at the call sites |
| Finer actions (`CHANGE_DESTINATION_TARGET`, and so on) | one name per check | the role table, the keys' list and the second factor's list grow by rows that always hold the same roles |

`tests/orgs/test_policy.py` fails for an action that is neither listed nor marked as
needing none, and for a route that changes something under a listed action without
asking. A service that does not ask at all is found by its own tests and by review
only.

When to revisit: a use needs the password for one role and not for another, or an
installation asks for a different list.
