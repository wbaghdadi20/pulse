# Roles and visibility (ADRs 0035, 0036)

`orgs/policy.py` holds `Action`, `SCOPE`, the organization and team tables, `allows` and `require`. Read it: it is
short, and it is the only place a role is compared.

## Where the check goes

- **Organization actions known from the method alone** (the organization's people): in the view, with
  `ActionsByMethod.actions = {"POST": Action.X}` or `permission_classes = [*defaults, Allows(Action.X)]`. They answer
  403 before the body is read.
- **An action that narrows once the body or the object is read** (an admin's invite is the owner's): list the method
  in `ActionsByMethod.narrowed`, so the view checks the role alone (`RoleAllows`, `policy.require_role`), and the
  service requires the narrower action in full (`members.role_again`, then `policy.require`): a refusal on role never
  asks for a second factor first.
- **Sensitive actions**: `RECENT_PASSWORD` in `orgs/policy.py` says which actions need a recent password, and for which
  `Use`. A view names the use, `ActionsByMethod.uses = {"POST": Use.CREATE}`, and `RecentPassword` (403
  `reauth_required`) is added after the role. A need known only from the body or after a lookup goes to the service,
  through `policy.require_recent_password(action, use, recent=recent_password)` (`recent_password=` on `orgs.invites.create_invite` and `resend_invite`,
  `notifications.services.change_destination`, `orgs.departures.remove_member` and `leave`, and
  `orgs.services.restore_organization`, whose public route answers the role's refusal as a 404).
- **Team actions**: in the service, after the object is loaded and the body validated:
  `policy.require(actor, Action.X, team_id)`. A team action asked without its team is decided by the organization
  role alone, so the mistake refuses.
- **Every write service checks its own action**, including those a field triggers: `monitors.services`
  `_require_to_change` adds `PUBLISH_MONITOR` (public page) and `LONG_MAINTENANCE` (a window past
  `MEMBER_MAINTENANCE_LIMIT`); `create_monitor` adds `SET_CONTACT` when `contact_id` names anyone but the caller, and both contact
  services add `NAME_CONTACT_BY_ID` (owner, admin) when an id names someone else: the answer would show their email.
- **What concerns oneself** is decided by `Actor.membership_id`, never by a role: leaving a team, stepping down as a
  monitor's contact (`monitors.services.clear_contact`). Guard `membership_id is not None`: a key is nobody. It still
  calls `policy.require_own_change(actor)`: an owner or admin needs their proven factor there too.
- **The second factor** (ADR 0056) is part of the same check: an `Actor` of a person carries `factor`
  (`SecondFactor`), and `allows`/`require` refuse an owner or admin from an unproven session (403 `mfa_required`, or
  `mfa_enrollment_required` with none), after the role and before `reauth_required`. Never check `factor` outside
  `orgs.policy`. `Actor.of(membership, factor)` takes it; a view passes `orgs.permissions.current_factor(request)`,
  a service taking a `Membership` takes `factor=` and keeps it when it reads the caller again; a command acting for
  people with no session says which state it assumes.
- **People changes** check again under the organization row lock (`orgs.members.require_again(caller, action,
  factor)`).
- **System paths** (the scheduled check, incidents opened by `evaluate_incidents`) take no actor.
- **API keys** (ADR 0039): `current_actor(request)` gives `Actor.of_key` for a key, whose `membership_id` is None:
  don't assume it is set wherever new code takes an `Actor`. `current_membership(request)` raises `KeyNotAllowed`
  for a key, so only views whose actions are all in `KEY_NEVER` may call it. `allows` refuses a key every action of
  `KEY_NEVER` first, and `require` raises `KeyNotAllowed` (403 `key_not_allowed`) before `RoleNotAllowed`.
  A key reads people only as membership ids: a serializer that shows a member's email goes through
  `orgs.serializers.shown_email(membership, self.context)`, and its view passes `context={"request": request}`;
  without the request the email is null for everyone (fails closed).

## Adding an action

1. `Action`, `SCOPE` and the right role sets in `orgs/policy.py`; in `MFA_ACTIONS` too when no team role holds it
   (`tests/orgs/test_mfa_policy.py` fails an action in neither).
2. The same in the second, hand-written copy of the table in `tests/orgs/test_policy.py`.
3. Whether a key may do it: in `KEY_NEVER` (people, keys, ownership, anything that needs a recent password) or in the test's
   written-out "keys may" set (`tests/orgs/test_policy.py`); a new action in neither fails that test.
4. Whether it needs a recent password: in `RECENT_PASSWORD` with its uses (which also puts it in `KEY_NEVER`), and in
   `RECENT_PASSWORD` or `NO_RECENT_PASSWORD` of `tests/orgs/test_policy.py`; an action in neither fails that test.
   Naming a use its action does not list raises `ValueError`.
5. A `Use` in `tests/orgs/test_route_actions.py` (`USES` or `ORGANIZATION_USES`) for each route that needs it; its
   key callers get `key_not_allowed` when the action is in `KEY_NEVER`.
6. The 403 in each operation's `extend_schema` (`openapi.role_refused(...)`); for an action in `KEY_NEVER`, `openapi.key_refused(...)` (or `orgs/openapi.py`'s
   `ROLE_NOT_ALLOWED`, `ROLE_OR_REAUTH` when it needs a recent password, built with it) and the sentence `openapi.KEY_REFUSED_TEXT` in the description
   (`tests/core/test_openapi.py` holds both).

## Visibility ("V1", ADR 0036)

- Every member reads every monitor and team; teams decide who changes, not who reads. The owner's and admins'
  only: the member list and pending invites (`SEE_MEMBERS`), API keys (`MANAGE_API_KEYS`), destinations and the
  delivery log (`MANAGE_DESTINATIONS`).
- No credentials in monitor URLs (`validate_http_url`; `migrate_all` preflight `CREDENTIALS_IN_URLS`). A credential
  field added later is write-only: a `"set": true` marker, kept when an update sends `null`, never logged or sent
  in an alert, encrypted at rest.
