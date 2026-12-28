# 14. A monitor is looked up together with its owner

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-11-24 (Tenancy, "Requests and the tenancy test"), 2026-12-02 (Teams, "Teams and the monitors they own") and 2026-12-02 (Roles, "Roles and who may do what": every member reads every monitor, ADR 0036; built), 2026-12-26 (Roles, "Remove, leave, rejoin, deactivate": how a membership ends; built)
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

> Replaced on 2026-12-02 by [ADR 0036](0036-visibility-inside-an-organization.md): every
> member of an organization reads every monitor, and each write checks the caller's role.
> The owner became the assignee on 2026-11-20, then the contact, who has no right from it.
>
> Replaced on 2026-11-20 by [ADR 0026](0026-schema-per-tenant.md): a monitor belongs to its
> organization, names are unique in it, and each organization has its own status page.

## Consequences

- The owner is a required argument, so a new view that forgets it fails type
  checking before it fails a test.
- `tests/monitors/test_ownership.py` lists every route that takes a monitor id and
  compares the list with the URL configuration. A route added without a test fails.
- Deleting an account deletes its monitors, checks, incidents and alerts.
- There is no sharing: no teams, and no role that sees every monitor. Adding one
  means changing the filter in `services._monitors`, the one place it lives.
- A monitor made private can stay on a page that a request started building just
  before the change, for at most one cache lifetime (the race ADR 0009 describes).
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

  > Since 2026-12-26 people are removed or leave, and the operator deactivates an account
  > (`make deactivate-user`). Deleting an account is not built (amendment of that day).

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

## Amended 2026-12-26 (Roles, "Remove, leave, rejoin, deactivate")

Built: how a person leaves an organization, by a removal, by leaving, or by an
operator's deactivation of their account. It replaces, in the amendment of
2026-11-20, "The Roles and members task brings removal": an account deleted from the
shell is still the only case that leaves monitors with a contact who has no account.

### The rule

A membership is **active** when `removed_at` is null, its account exists and
`users.is_active` is true. `MembershipQuerySet.active()` is the one definition; the
request's own lookup, the member list, contacts, teams and `GET /me/organizations`
use it. One transaction (`orgs.departures`) ends a membership with everything that
rests on it: the pending invites the person made, and those made to their email, are
revoked, its monitors lose it as contact and
are still checked in their teams, its places in teams are deleted. The row stays,
with who ended it and, in `former_user_id`, whose it was: its `user_id` is emptied, and
`ck_membership_former_user` keeps the two apart. Coming back is a new membership, in no team.

The owner is never removed and never leaves others behind: ownership is transferred
first. The owner alone who leaves deletes the organization, restorable; their
membership does not end, so a restore finds its owner.

### Options

| Choice | Options | Taken, and its cost |
| --- | --- | --- |
| What a removal leaves | delete the row; keep it, with `removed_at` | kept: "who was Bob, and which monitors were his" stays answerable. Costs: every read of memberships must say `active()`, and one person can have several rows |
| What the previous release does with an ended membership | it does not know `removed_at`, and would give the person their role back while a release rolls and after a rollback. Say so, with the steps to take; refuse the rollback; a step in the rollback; empty `user_id` at the end, which v0.2.0 already reads as no access, and keep the person in a column of its own | empty it: closed with no step to forget, for the roll too, and `uq_membership_user_organization` stays as it was, since an ended row has no user. Refusing would keep every organization on a release that has to go because one person was removed. Costs: a column, and whoever names a membership's person reads `Membership.person`, not `user` |
| The leaver's monitors | turn them off; give them to the owner; leave them without a contact | without a contact, still checked: the owner would collect monitors nobody chose for them |
| The race with setting a contact | the contact services take the organization's row; they lock the contact's membership `FOR SHARE` | the membership: two contact changes never wait for each other, only for the end of that membership. Costs: Django has no `FOR SHARE`, so it is raw SQL (`orgs.members`). It is taken before the monitor's row, as a removal does |
| The API keys a leaver made | revoke them; keep them | kept (ADR 0039): a key belongs to its organization or team. Costs: a leaver who copied one still holds it; whoever removes them checks the key list |
| Pending invites to the leaver's own email (several may be pending, ADR 0040) | refuse them when accepted, comparing dates; revoke the others when one is used; revoke them when the membership ends | when it ends: it also stops the invites pending before this release, one rule covers a removal, leaving and a deactivation, and whoever revoked it is in the audit log. Costs: an invite made on purpose for a second role is lost with the membership; invite again |
| Who deactivates an account | an admin; an operator | an operator: an account is global, and one organization's admin must not close it for the others |
| A deactivation's transactions | one over all; the account first, then one per organization | the second: no lock over several organizations. Stopped partway, nobody can use the account, nor an invite it made, and run again it finishes |
| What closes the account | `is_active` alone; its password made unusable too | both: the previous release does not read `is_active`, and refuses a login, a reset link and a recovery proof to an account without a password. Costs: the old password is gone for good |
| Deactivating the owner of a deleted organization | refuse; allow | allowed: the owner deleted it. Costs: nobody can restore it, the operator included (`no_owner`, ADR 0061) |

### How much one removal does

It grows with what the person holds, which nothing limits today, but not in
statements: 14 to 18 of them, whatever the number of monitors, teams and invites
(`test_a_removal_makes_as_many_statements_whatever_they_hold`).

| Monitors they are the contact of | Teams | Statements | Time |
| --- | --- | --- | --- |
| 0 | 0 | 14 | 15 to 18 ms |
| 10 | 1 | 16 | 23 to 24 ms |
| 100 | 10 | 16 | 30 to 37 ms |
| 1,000 | 100 | 16 | 105 to 148 ms |
| 10,000 | 1,000 | 16 | 639 to 752 ms |

With no invite to revoke; revoking any adds 2 statements, one `UPDATE` and one `INSERT`.
Measured 2026-12-26, two runs each, Postgres 16 in Docker on a 16-core development
host that other work shared: the growth is the evidence, not the milliseconds.

It is one transaction and not batches, because the rule must hold at the commit: no
monitor and no team may name an ended membership, and a part that failed would leave
exactly that. What it holds meanwhile: the organization's row, so other changes to
its people wait; the person's monitors, which a due check skips until the next tick.
No other organization waits.

It writes one audit entry per monitor and per team, and one log line with their ids.
From about 2,500 ids that line passes 16 KB, where Docker's log driver splits it: the
audit entry holds the same ids and is the record.

**Assumed**: one person is rarely the contact of more than 1,000 monitors. Check it in
an organization's schema: `SELECT contact_id, count(*) FROM monitors GROUP BY 1 ORDER
BY 2 DESC LIMIT 5`.

### Known limits

- The previous release gives an ended membership no access, and a deactivated account
  no login, but cannot end a membership itself: while it runs again after a rollback,
  nobody is removed or leaves. While both run, it can store as a monitor's contact
  someone whose membership ends in the same moment: tried, they have no access, and
  Pulse sends a contact nothing. Clearing or setting the contact corrects it.
- A deactivation has no undo, and an account is never deleted.
- A removed person keeps what they copied: monitors' URLs, API keys.
- An invite to another address of theirs still works: Pulse cannot tell that two
  addresses are one person. The README says to look at the pending list.
- Nobody is told by mail that they were removed.

### When to revisit

- **That query answers more than 5,000, or a removal takes over a second** (the
  request's duration in the log): clear the contacts in batches first, under a mark on
  the membership that already refuses new ones, then end it.
- **People ask for a deactivation undone**: an operator's command that sets
  `is_active` again and gives the person a way to choose a password (a reset link goes
  only to an account that has one); memberships come back by invitation.
- **Leavers' keys are used after they left** (`last_used_at` of a key whose
  `created_by_id` is an ended membership): list a leaver's keys in the answer to the removal.
- **Someone asks for their personal data to be erased**: deleting an account, with
  what the kept memberships and audit entries then show.
