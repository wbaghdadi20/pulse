# 31. Three roles, and one table of who may do what

- Status: accepted
- Date: 2026-11-25 (Roles and who may do what)

## Context

Up to now an organization had one person, its owner, and reaching a monitor meant
"a member here, and the monitor is assigned to me". A monitor assigned to nobody
was checked, but no API call reached it. The roles and members tickets bring
invites, assignment, transfer of ownership, removal and deletion, so the API must
answer, for every action, whether the caller may do it. Example: in Acme, Alice is
the owner, Bob an admin, Carol a member. Carol's `shop` is visible to all three,
Bob's `api` to Bob and Alice, the unassigned `blog` to Alice and Bob.

## Options

| Roles | Gives | Costs |
| --- | --- | --- |
| Owner and member only | simplest | the owner alone could assign monitors or invite anyone |
| **Owner, admin, member; one owner** (decided by the owner) | someone else can run the organization day to day; one person answers for it | a third role in every rule |
| Custom roles or per-permission grants | any shape | a permission editor nobody has asked for; every check becomes data |

| Who makes admins | Gives | Costs |
| --- | --- | --- |
| Any admin | the owner is not needed | any admin makes a new admin in two steps: invite a member, then promote them |
| **The owner only** (decided by the owner) | the set of admins is the owner's choice | the owner must be around to add or remove an admin |

| Where the rule lives | Gives | Costs |
| --- | --- | --- |
| `if membership.role == ...` in each view or service | nothing new | the table is spread over the code, and one forgotten comparison is a hole |
| Django's permissions and groups (`auth.Permission`) | the framework's own | per user, not per organization; rows to keep in sync with the code |
| **One function over one mapping, `orgs/policy.py`** | the whole table in one screen; one test per cell | every new action is a line there and a line in its test |

| Where the role comes from | Gives | Costs |
| --- | --- | --- |
| A claim in the access token | no lookup | a demoted admin keeps their power until the token expires (15 minutes) |
| **The membership, read with the token's session on every request** | a change applies from the next request | nothing more: the membership was already read in that query |

| Answer to a role that may not | Gives | Costs |
| --- | --- | --- |
| 404 everywhere | reveals nothing | a member could not tell "not allowed" from "does not exist" for things they can see exist (their organization) |
| **403 for an action, 404 for a monitor the caller may not see** | the response contract of "Requests and the tenancy test": a monitor's id is never confirmed, an action on what the caller can see is refused plainly | two answers to keep apart |

## Decision

- **`memberships.role`** is `owner`, `admin` or `member` (`ck_membership_role`).
  **One owner per organization**: `uq_membership_one_owner`, a partial unique index
  on `(organization_id)` where `role = 'owner'`, with no condition on removal: an
  owner membership is never removed, ownership is transferred first. Migration
  `orgs.0004` adds both; existing rows keep `owner`.
- **`orgs/policy.py`**: an `Action` enum, `TABLE`, one mapping from role to the set
  of actions it allows, and `allows(role, action)`. No other code decides by role.
  The owner may do every action; an admin every one but inviting, revoking an
  invite of, promoting to, demoting or removing an admin, transferring ownership,
  deleting and restoring the organization; a member only releasing a monitor
  assigned to them, and what any member does with their own monitors. A role not in
  the table may do nothing.
- **`policy.require(membership, action)`** raises `RoleNotAllowed`, a
  `ForbiddenError` with code `role_not_allowed`, which the central handler maps to
  403 `{"detail": "Your role in this organization does not allow this.", "code":
  "role_not_allowed"}`. The code tells it apart from `reauth_required`.
- **`orgs.permissions.Allows(action)`** returns the DRF permission class for an
  action (one class per action, cached). It goes after `IsMember`; with
  `accounts.permissions.sensitive(Allows(...))` the role's 403 comes before
  `RecentPassword` asks for the password (ADR 0030). The services that change
  people or organizations ("Invites and role changes" onwards) call `require`
  again after re-reading the caller's membership inside their transaction, so a
  role changed between the two checks is caught. When the action depends on the
  target (inviting or removing a member against an admin), the view checks the
  action every case needs and the service the one the target makes it.
- **Monitors**: `monitors.services._monitors(caller)` gives an owner or an admin
  every monitor of the organization, unassigned ones included, and a member those
  assigned to them, in one query with the latest check and the assignee's
  membership and account (`select_related`). Every per-monitor route goes through
  `get_monitor(pk, caller)`, so a member's request for any other monitor is the 404
  of an id never used. Answers carry `assignee`, `{"id", "email"}` or null, read
  only.
- **`PATCH /t/<slug>/`** (`status_origins`) is for the owner and admins.
- `caller` names the membership making a request in the monitor services;
  `assignee` only the membership a monitor is assigned to.

## Consequences

- The whole table is `orgs/policy.py`, and `tests/orgs/test_policy.py` writes it
  out a second time, one test per cell: a change has to be made in both.
- A change of role applies from the next request; nothing is cached.
- An admin is refused every owner-only action by the table; the endpoints for most
  of them come with the later tickets, which add `Allows(...)` or `require` and
  their rows.
- A member can still create monitors (assigned to themselves) and change, check
  and delete them, as before roles.
- Postgres enforces one owner and the three values, not the table: nothing in the
  database stops code from writing `admin` where `member` was meant.
- A load-test database seeded before roles has 50 owners in one organization and
  `orgs.0004` cannot apply to it: it is seeded again (LOADTEST.md).
- Nothing re-checks the role inside a transaction yet: no API call changes a role,
  and the monitor writes and `change_status_origins` read it once, with the token.
  "Invites and role changes" brings the re-read.
- A member can make a monitor public, and so write on the organization's public
  status page (its name, an incident's cause). The table has no row for it; a
  follow-up is proposed for the owner's decision (SECURITY.md, open limits).
- A member still learns that a monitor name is taken (409) and, from sequential
  ids, roughly how many monitors exist; only the 404 is kept silent.
- An answer's `assignee.email` is shown only for a membership of this
  organization; a foreign id, which the services refuse to store, shows `null`.
- Later tickets add rows: reading the audit log, destinations, routes and tags.
