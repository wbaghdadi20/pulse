# 14. A monitor is looked up together with its owner

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-11-24 (Tenancy, "Requests and the tenancy test"), 2026-12-02 (Teams, "Teams and the monitors they own") and 2026-12-02 (Roles, "Roles and who may do what": every member reads every monitor, ADR 0036; built)
- Date: 2026-11-12 (D8)

## Context

With accounts in place, any logged-in user could still read, change and delete
any monitor by putting its id in the URL (SECURITY.md, attack 2). Each monitor
needs an owner, and every path to a monitor has to respect it.

## Options

1. **Compare in each view**: load the monitor, then `if monitor.owner != user`.
   Seven places today. The one that is forgotten is the vulnerability.
2. **DRF object permissions** (`has_object_permission`). The framework's own
   mechanism. Its answer is 403, which confirms the id exists, and with plain
   `APIView` each view must remember to call `check_object_permissions`.
3. **Put the owner in the query** (chosen): `WHERE id = %s AND owner_id = %s`.
   A row that is not yours is never loaded.
4. **Postgres row-level security.** The database enforces it even for raw SQL.
   Every connection must first be told who the user is, and the workers, which
   act for all owners, need a way around it. Too much machinery for one table.

## Decision

- `Monitor.owner` is a required foreign key to the user, set from the token when
  the monitor is created. It is not a serializer field, so a body cannot set it.
- `services.get_monitor(pk, owner)` and `services.list_monitors(owner)` filter by
  owner. Views call `own_monitor(request, pk)`, which passes the caller. Checks,
  uptime and incidents hang off the monitor that call returns.
- Someone else's monitor raises `MonitorNotFound`, the same error and the same
  body as an id that was never used.
- Names are unique per owner (`uq_monitor_owner_name`). Unique across everyone,
  a 409 would tell one user which names another has taken.
- `Monitor.is_public` (default false) decides whether a monitor is on the status
  page. The page reads public monitors of every owner and nothing else. Creating
  or deleting a public monitor, or changing what the page shows of it, drops the
  cached page on commit ([ADR 0009](0009-status-page-cache.md), amended 2026-12-27).
- Celery tasks load monitors by id without an owner: they act for the system.

## Consequences

- The owner is a required argument, so a new view that forgets it fails type
  checking before it fails a test.
- `tests/monitors/test_ownership.py` lists every route that takes a monitor id and
  compares the list with the URL configuration. A route added without a test fails.
- Deleting an account deletes its monitors, checks, incidents and alerts.
- There is no sharing: no teams, and no role that sees every monitor. Adding one
  means changing the filter in `services._monitors`, the one place it lives.
- A monitor made private could stay on a page that a request started building just
  before the change, for at most one cache lifetime (the race ADR 0009 describes).
  Since 2026-12-27 it does not ([ADR 0072](0072-status-page-builds.md)).
- Monitors that existed before accounts have no owner to be given. Migration
  `0009` needs an empty `monitors` table.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

A monitor belongs to an organization, and inside it is assigned to a membership
([ADR 0026](0026-schema-per-tenant.md)):

- The organization is the schema the monitor is in. A monitor of another
  organization is out of reach of every query, whatever the code filters.
- `Monitor.owner` became `Monitor.assignee`: a membership id with no database
  constraint (no foreign key crosses schemas), possibly empty. It is set from the
  caller's membership, never from the body.
  `orgs.members.require_active_member` refuses a membership that is missing,
  inactive or of another organization, and every service that sets an assignee
  calls it.
- `services.get_monitor(pk, caller)` and `services.list_monitors(caller)`
  filter by the caller's membership, until the Roles and members task's roles widen it. A monitor
  assigned to someone else answers 404, as before.
- Names are unique per organization (`uq_monitor_name`), not per owner. A
  409 tells a member that a colleague uses that name, inside one organization
  only.
- The status page is per organization: its public monitors, whoever they are
  assigned to.
- Deleting an account no longer deletes its monitors. No API call deletes or
  deactivates an account; one deleted from the shell leaves its monitors assigned
  to a membership with no account, and still checked. The Roles and members task brings removal from
  an organization, which unassigns the leaver's monitors, and an operator command
  to deactivate an account. Deleting an account comes later.

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-11-24 (Tenancy, "Requests and the tenancy test")

- `tests/monitors/test_ownership.py` is now
  `tests/monitors/test_assigned_to_another_member.py`. Members of other
  organizations, and people in none, are covered by the tenancy test,
  `tests/orgs/test_every_route.py`, over every route and method.

When to revisit: a test of access that the tenancy test cannot express (a role that sees some monitors of a colleague and not others) goes back next to the ownership tests.

## Accepted 2026-12-02, planned: reading and changing by team and role ([ADR 0036](0036-visibility-inside-an-organization.md))

Not built yet; until it is, the rule above holds. ADR 0036 replaces this ADR's
rule that inside an organization a member reaches a monitor only as its
assignee: every member of the organization reads every monitor (decided by the
project owner on 2026-12-02), and every read still goes through one function,
`_monitors(caller)`, so a per-team "members only" switch can be added there
later; it is not built now. With it:

- Changes depend on the caller's organization role and their role in the
  monitor's team ([ADR 0035](0035-roles-in-two-scopes.md)). Every service that
  changes a monitor takes the caller and checks its own action before writing.
  A refused change on a monitor the caller can read is 403 `role_not_allowed`;
  404 stays for what they cannot read or what is not in this organization.
- A monitor belongs to at most one team ([ADR 0034](0034-teams.md)); one in no
  team is the organization's, changed by the owner and admins. The assignee is
  renamed `contact`, the person to ask, and no longer grants access.
- A monitor URL with a user name or password is refused, since every member
  reads the URL.
- `tests/orgs/test_every_route.py` gains a fourth caller, a member of the
  organization in no team, who gets 403 on every unsafe method of every route
  under `/t/<slug>/` except a written list, and a per-role test checks each
  route's action. `tests/monitors/test_assigned_to_another_member.py` becomes a
  test of another team's monitors. The signal of the amendment of 2026-11-24 (a
  role that sees some of a colleague's monitors and not others) fires only if
  the per-team switch is built, and then those tests sit next to the role
  tests, as it said.

What stays: an organization's monitors are out of reach of every other
organization, and the public status page shows public monitors only.

When to revisit: when ADR 0036 is built (its pull request amends this note with what was built) or reopened; this note makes no choice of its own.

## Amended 2026-12-02 (Teams, "Teams and the monitors they own")

What was built of [ADR 0034](0034-teams.md) (teams, and the contact); its choices
and their options are recorded there.

- `Monitor.assignee` is `Monitor.contact`: the column `assignee_id` renamed
  `contact_id` in place, no row changed. It is the person to ask about the
  monitor, set from the caller's membership when a monitor is created, as before.
- A monitor belongs to at most one team (`monitors.team_id`, a foreign key inside
  the organization's schema); a monitor in no team is the organization's own.
  `team_id` is given when a monitor is created, `null` allowed, and never changed by
  a `PATCH`.
- Who reaches a monitor does not change yet: `get_monitor(pk, caller)` and
  `list_monitors(caller)` still filter by the caller's membership, now through
  `contact`, and the team grants nothing. Answers carry `team` and `contact`,
  joined in the monitor's own query.

Options for this step: open reads to every member now, with the team, or keep the
contact filter until roles in two scopes are built (chosen). Opening reads now
would let every member change every monitor, since no role check exists yet; the
filter costs nothing more than before, and the routes stay as they are.

When to revisit: when "Roles and who may do what" is built: every member then reads
every monitor ([ADR 0036](0036-visibility-inside-an-organization.md)), as the
planned note above says, and this filter goes.

## Amended 2026-12-02 (Roles, "Roles and who may do what")

Built: the change accepted above ([ADR 0036](0036-visibility-inside-an-organization.md),
its amendment of the same day). Who sees what is no longer this ADR's rule.

- `_monitors(caller)` no longer filters: every member of the organization reads
  every monitor, its uptime and its incidents, through `get_monitor(pk, caller)`
  and `list_monitors(caller)`, where `caller` is now an `orgs.policy.Actor`. It
  stays the one read, so a per-team "members only" switch is one filter there.
- The owner is no longer in the query, so the query no longer guards changes:
  every service that changes a monitor checks the caller's role for its own
  action on the monitor's team (ADR 0035, 0036). A colleague's monitor answers 200
  to a read and 403 `role_not_allowed` to a refused change, no longer 404; 404
  stays for an id that is not in this organization's schema.
- `tests/monitors/test_assigned_to_another_member.py` is
  `tests/monitors/test_monitors_of_another_team.py`: reads 200 for every member,
  changes 403 outside the caller's team, and the same list of routes by id,
  compared with the URL configuration.

What this ADR chose, a filter in the query instead of a check per view, is kept
for the reason it gave: no view compares roles. The check moved from the query
into each write service, where the action is named once; the options are in
ADR 0036.

When to revisit: when the per-team switch is built (a monitor of a team closed to
the caller answers 404 again), the filter returns to `_monitors(caller)`, and this
ADR's rule with it, for those teams.
