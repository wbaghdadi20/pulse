# Roles and visibility (ADRs 0035, 0036)

`orgs/policy.py` holds `Action`, `SCOPE`, the organization and team tables, `allows` and `require`. Read it: it is
short, and it is the only place a role is compared.

## Where the check goes

- **Organization actions known from the method alone** (the organization's people): in the view, with
  `ActionsByMethod.actions = {"POST": Action.X}` or `permission_classes = [*defaults, Allows(Action.X)]`. They answer
  403 before the body is read.
- **Sensitive actions**: `sensitive(Allows(Action.X))` adds `RecentPassword` (403 `reauth_required`). A need known
  only from the body goes to the service (`recent_password=` on `orgs.invites.create_invite`).
- **Team actions**: in the service, after the object is loaded and the body validated:
  `policy.require(actor, Action.X, team_id)`. A team action asked without its team is decided by the organization
  role alone, so the mistake refuses.
- **Every write service checks its own action**, including those a field triggers: `monitors.services`
  `_require_to_change` adds `PUBLISH_MONITOR` (public page) and `LONG_MAINTENANCE` (a window past
  `MEMBER_MAINTENANCE_LIMIT`); `create_monitor` adds `SET_CONTACT` when `contact_id` names anyone but the caller, and both contact
  services add `NAME_CONTACT_BY_ID` (owner, admin) when an id names someone else: the answer would show their email.
- **What concerns oneself** is decided by `Actor.membership_id`, never by a role: leaving a team, stepping down as a
  monitor's contact (`monitors.services.clear_contact`). Guard `membership_id is not None`: a key is nobody.
- **People changes** check again under the organization row lock (`orgs.members.require_again`).
- **System paths** (the scheduled check, incidents opened by `evaluate_incidents`) take no actor.
- `Actor.key_id` is there for API keys (ADR 0039), not built yet: don't assume `membership_id` is set wherever new
  code takes an `Actor`.

## Adding an action

1. `Action`, `SCOPE` and the right role sets in `orgs/policy.py`.
2. The same in the second, hand-written copy of the table in `tests/orgs/test_policy.py`.
3. A `Use` in `tests/orgs/test_route_actions.py` (`USES` or `ORGANIZATION_USES`) for each route that needs it.
4. The 403 in each operation's `extend_schema` (`ROLE_NOT_ALLOWED`, or `ROLE_OR_REAUTH` with `sensitive`).

## Visibility ("V1", ADR 0036)

- Every member reads everything in the organization; teams decide who changes, not who reads. The member list and
  pending invites are the owner's and admins' (`SEE_MEMBERS`).
- No credentials in monitor URLs (`validate_http_url`; `migrate_all` preflight `CREDENTIALS_IN_URLS`). A credential
  field added later is write-only: a `"set": true` marker, kept when an update sends `null`, never logged or sent
  in an alert, encrypted at rest.
