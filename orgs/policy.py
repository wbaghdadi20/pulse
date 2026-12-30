"""The role table: what each role may do, in the organization and in a team. No other
code decides by role. Why two scopes and these rows: docs/adr/0035."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, StrEnum
from functools import cached_property
from typing import TYPE_CHECKING

from accounts.errors import ReauthRequired
from teams.models import TeamMember, TeamRole

from .errors import (
    KeyNotAllowed,
    MfaEnrollmentRequired,
    MfaRequired,
    RoleNotAllowed,
)
from .limits import LimitName
from .models import Membership, MembershipRole

if TYPE_CHECKING:
    from apikeys.models import ApiKey


class Scope(Enum):
    ORGANIZATION = "organization"
    TEAM = "team"


class Action(StrEnum):
    CREATE_TEAM = "create_team"
    DELETE_TEAM = "delete_team"
    SET_TEAM_LEAD = "set_team_lead"
    MOVE_MONITOR = "move_monitor"
    CHANGE_TEAM = "change_team"
    ADD_TEAM_MEMBER = "add_team_member"
    REMOVE_TEAM_MEMBER = "remove_team_member"
    CREATE_MONITOR = "create_monitor"
    CHANGE_MONITOR = "change_monitor"
    CHECK_MONITOR = "check_monitor"
    OPEN_INCIDENT = "open_incident"
    PUBLISH_MONITOR = "publish_monitor"
    DELETE_MONITOR = "delete_monitor"
    SET_CONTACT = "set_contact"
    NAME_CONTACT_BY_ID = "name_contact_by_id"
    LONG_MAINTENANCE = "long_maintenance"
    SEE_MEMBERS = "see_members"
    INVITE_MEMBER = "invite_member"
    INVITE_ADMIN = "invite_admin"
    SET_ADMIN = "set_admin"
    REMOVE_MEMBER = "remove_member"
    REMOVE_ADMIN = "remove_admin"
    TRANSFER_OWNERSHIP = "transfer_ownership"
    MANAGE_API_KEYS = "manage_api_keys"
    MANAGE_DESTINATIONS = "manage_destinations"
    DELETE_ORGANIZATION = "delete_organization"


# A team member's maintenance window ends at most this long after it began; a
# later end needs LONG_MAINTENANCE. Nobody sets one ending more than MAX_MAINTENANCE
# after the request.
MEMBER_MAINTENANCE_LIMIT = timedelta(hours=24)
MAX_MAINTENANCE = timedelta(days=92)

SCOPE: dict[Action, Scope] = {
    Action.CREATE_TEAM: Scope.ORGANIZATION,
    Action.DELETE_TEAM: Scope.ORGANIZATION,
    Action.SET_TEAM_LEAD: Scope.ORGANIZATION,
    Action.MOVE_MONITOR: Scope.ORGANIZATION,
    Action.CHANGE_TEAM: Scope.TEAM,
    Action.ADD_TEAM_MEMBER: Scope.TEAM,
    Action.REMOVE_TEAM_MEMBER: Scope.TEAM,
    Action.CREATE_MONITOR: Scope.TEAM,
    Action.CHANGE_MONITOR: Scope.TEAM,
    Action.CHECK_MONITOR: Scope.TEAM,
    Action.OPEN_INCIDENT: Scope.TEAM,
    Action.PUBLISH_MONITOR: Scope.TEAM,
    Action.DELETE_MONITOR: Scope.TEAM,
    Action.SET_CONTACT: Scope.TEAM,
    Action.NAME_CONTACT_BY_ID: Scope.ORGANIZATION,
    Action.LONG_MAINTENANCE: Scope.TEAM,
    Action.SEE_MEMBERS: Scope.ORGANIZATION,
    Action.INVITE_MEMBER: Scope.ORGANIZATION,
    Action.INVITE_ADMIN: Scope.ORGANIZATION,
    Action.SET_ADMIN: Scope.ORGANIZATION,
    Action.REMOVE_MEMBER: Scope.ORGANIZATION,
    Action.REMOVE_ADMIN: Scope.ORGANIZATION,
    Action.TRANSFER_OWNERSHIP: Scope.ORGANIZATION,
    Action.MANAGE_API_KEYS: Scope.ORGANIZATION,
    Action.MANAGE_DESTINATIONS: Scope.ORGANIZATION,
    Action.DELETE_ORGANIZATION: Scope.ORGANIZATION,
}

_TEAM_MEMBER = frozenset(
    {
        Action.CREATE_MONITOR,
        Action.CHANGE_MONITOR,
        Action.CHECK_MONITOR,
        Action.OPEN_INCIDENT,
    }
)
_TEAM_LEAD = _TEAM_MEMBER | {
    Action.CHANGE_TEAM,
    Action.ADD_TEAM_MEMBER,
    Action.REMOVE_TEAM_MEMBER,
    Action.PUBLISH_MONITOR,
    Action.DELETE_MONITOR,
    Action.SET_CONTACT,
    Action.LONG_MAINTENANCE,
}

_OWNER_ONLY = frozenset(
    {
        Action.INVITE_ADMIN,
        Action.SET_ADMIN,
        Action.REMOVE_ADMIN,
        Action.TRANSFER_OWNERSHIP,
        Action.DELETE_ORGANIZATION,
    }
)

ORGANIZATION_TABLE: dict[str, frozenset[Action]] = {
    MembershipRole.OWNER: frozenset(Action),
    MembershipRole.ADMIN: frozenset(Action) - _OWNER_ONLY,
    MembershipRole.MEMBER: frozenset(),
}
TEAM_TABLE: dict[str, frozenset[Action]] = {
    TeamRole.LEAD: _TEAM_LEAD,
    TeamRole.MEMBER: _TEAM_MEMBER,
}

# The actions only owners and admins hold: a role that grants any of them needs a
# second factor, proven by the session for every action it takes (docs/adr/0056).
# Listed, not derived, so granting one to a team role fails
# tests/orgs/test_mfa_policy.py instead of dropping the factor.
MFA_ACTIONS = frozenset(
    {
        Action.CREATE_TEAM,
        Action.DELETE_TEAM,
        Action.SET_TEAM_LEAD,
        Action.MOVE_MONITOR,
        Action.NAME_CONTACT_BY_ID,
        Action.SEE_MEMBERS,
        Action.INVITE_MEMBER,
        Action.INVITE_ADMIN,
        Action.SET_ADMIN,
        Action.REMOVE_MEMBER,
        Action.REMOVE_ADMIN,
        Action.TRANSFER_OWNERSHIP,
        Action.MANAGE_API_KEYS,
        Action.MANAGE_DESTINATIONS,
        Action.DELETE_ORGANIZATION,
    }
)


class Use(StrEnum):
    """What an action is used for, where the action alone does not say whether it
    needs a recent password."""

    CREATE = "create"
    RESEND = "resend"
    CHANGE = "change"
    CHANGE_TARGET = "change_target"
    SWITCH_ON = "switch_on"
    DELETE = "delete"
    RESTORE = "restore"
    ROTATE = "rotate"


# The actions that need a password typed in the last 5 minutes, and for which uses
# (docs/adr/0035, amended 2026-12-26). What needs none has no Use and is never asked
# about: revoking an admin's invite, or renaming, pinging or switching off a
# destination, or ending a replaced secret early. An action left out needs none either, and tests/orgs/test_policy.py
# fails until it is marked so.
RECENT_PASSWORD: dict[Action, frozenset[Use]] = {
    Action.INVITE_ADMIN: frozenset({Use.CREATE, Use.RESEND}),
    Action.SET_ADMIN: frozenset({Use.CHANGE}),
    Action.REMOVE_MEMBER: frozenset({Use.DELETE}),
    Action.REMOVE_ADMIN: frozenset({Use.DELETE}),
    Action.TRANSFER_OWNERSHIP: frozenset({Use.CHANGE}),
    # Whatever adds a live receiver of alerts, deleting one, and a new secret for one.
    Action.MANAGE_DESTINATIONS: frozenset(
        {
            Use.CREATE,
            Use.CHANGE_TARGET,
            Use.SWITCH_ON,
            Use.DELETE,
            Use.RESTORE,
            Use.ROTATE,
        }
    ),
    Action.DELETE_ORGANIZATION: frozenset({Use.DELETE, Use.RESTORE}),
}


def needs_recent_password(action: Action, use: Use) -> bool:
    """ValueError for a use that a listed action does not name: a check that names
    the wrong use fails, rather than letting everyone past."""
    if action not in RECENT_PASSWORD:
        return False
    if use not in RECENT_PASSWORD[action]:
        raise ValueError(f"{action} is not listed with the use {use}.")
    return True


def require_recent_password(action: Action, use: Use, *, recent: bool) -> None:
    """For a need known only after the body or a lookup; a view that knows it from
    the method names the use in ActionsByMethod.uses. `recent`: from the caller's
    request (accounts.services.password_is_recent)."""
    if needs_recent_password(action, use) and not recent:
        raise ReauthRequired


class SecondFactor(StrEnum):
    """Where a person's session stands with their second factor."""

    PROVEN = "proven"
    NOT_PROVEN = "not_proven"
    NOT_ENROLLED = "not_enrolled"


def role_needs_second_factor(role: str | None) -> bool:
    """Whether someone holding this organization role keeps a second factor, and
    proves it before every action: their role grants an action only owners and
    admins hold (the owner's decision, 2026-12-15)."""
    if role is None:
        return False
    return bool(ORGANIZATION_TABLE.get(role, frozenset()) & MFA_ACTIONS)


class KeyKind(StrEnum):
    SERVICE = "service"


# What an API key never does, whatever its role (docs/adr/0039).
_KEYS_NEVER_ON_PEOPLE = frozenset(
    {
        Action.SEE_MEMBERS,
        Action.INVITE_MEMBER,
        Action.INVITE_ADMIN,
        Action.SET_ADMIN,
        Action.REMOVE_MEMBER,
        Action.REMOVE_ADMIN,
        Action.SET_TEAM_LEAD,
        Action.ADD_TEAM_MEMBER,
        Action.REMOVE_TEAM_MEMBER,
    }
)
_KEYS_NEVER_ON_KEYS = frozenset({Action.MANAGE_API_KEYS})
# Who owns the organization, and who answers for a monitor, are people's choices.
_KEYS_NEVER_ON_OWNERSHIP = frozenset(
    {Action.TRANSFER_OWNERSHIP, Action.NAME_CONTACT_BY_ID}
)
# Until routes, a destination receives every alert of the organization: a key that
# leaked could copy every incident to its holder's URL (docs/adr/0046).
_KEYS_NEVER_ON_DESTINATIONS = frozenset({Action.MANAGE_DESTINATIONS})
# A key has no password to confirm.
_KEYS_NEVER_WITH_A_PASSWORD = frozenset(RECENT_PASSWORD)
KEY_NEVER = (
    _KEYS_NEVER_ON_PEOPLE
    | _KEYS_NEVER_ON_KEYS
    | _KEYS_NEVER_ON_OWNERSHIP
    | _KEYS_NEVER_ON_DESTINATIONS
    | _KEYS_NEVER_WITH_A_PASSWORD
)


@dataclass(frozen=True)
class KeyRule:
    """A kind of key: the action that creates one, how long one may last, the limit
    its requests are counted against, and what it never does."""

    created_with: Action
    longest_expiry: timedelta
    rate_limit: LimitName
    never: frozenset[Action]


KEY_RULES: dict[KeyKind, KeyRule] = {
    KeyKind.SERVICE: KeyRule(
        Action.MANAGE_API_KEYS,
        timedelta(days=365),
        "api_key_requests_per_minute",
        KEY_NEVER,
    ),
}


class _TeamRolesOf(Mapping[int, str]):
    """A person's role in each of their teams, by team id: read in one query the
    first time it is asked for, in the schema the connection is in then."""

    def __init__(self, membership_id: int) -> None:
        self.membership_id = membership_id

    @cached_property
    def _roles(self) -> dict[int, str]:
        rows = TeamMember.objects.filter(membership_id=self.membership_id)
        return dict(rows.values_list("team", "role"))

    def __getitem__(self, team_id: int) -> str:
        return self._roles[team_id]

    def __iter__(self) -> Iterator[int]:
        return iter(self._roles)

    def __len__(self) -> int:
        return len(self._roles)


@dataclass(frozen=True)
class Actor:
    """Who acts, as the table sees them: a membership or an API key. A team key has
    no organization role."""

    organization_role: str | None
    team_roles: Mapping[int, str]
    membership_id: int | None
    key_id: int | None = None
    key_kind: KeyKind | None = None
    factor: SecondFactor | None = None

    def __post_init__(self) -> None:
        if (self.membership_id is None) == (self.key_id is None):
            raise ValueError("An actor is one membership or one key.")
        if (self.key_id is None) != (self.key_kind is None):
            raise ValueError("A key has an id and a kind.")
        if (self.membership_id is None) != (self.factor is None):
            raise ValueError("A person has a second factor's state; a key has none.")

    @classmethod
    def of(cls, membership: Membership, factor: SecondFactor) -> Actor:
        """`factor`: where the person's session stands, from their request
        (accounts.authentication.Access), kept across a re-read of the membership."""
        return cls(
            membership.role, _TeamRolesOf(membership.pk), membership.pk, factor=factor
        )

    @classmethod
    def of_key(cls, key: ApiKey) -> Actor:
        """An organization key holds its role in the organization, a team key its
        role in its team and none in the organization."""
        if key.team_id is None:
            return cls(key.role, {}, None, key.pk, KeyKind.SERVICE)
        return cls(None, {key.team_id: key.role}, None, key.pk, KeyKind.SERVICE)


def allows(actor: Actor, action: Action, team_id: int | None = None) -> bool:
    """The organization role first; for a team action on a known team, then the
    actor's role in that team. A team action asked without its team is decided by
    the organization role alone, so the mistake refuses rather than allows. A key
    never does what its kind never does, whatever its roles; an owner or admin
    does nothing from a session that has not proven their second factor."""
    return (
        not _never_for_key(actor, action)
        and _role_allows(actor, action, team_id)
        and _factor_missing(actor) is None
    )


def require(actor: Actor, action: Action, team_id: int | None = None) -> None:
    """KeyNotAllowed before RoleNotAllowed: a key is told no role would help. The
    second factor's refusal after the role's: someone the role refuses is never told
    about a factor."""
    require_role(actor, action, team_id)
    missing = _factor_missing(actor)
    if missing is not None:
        raise missing


def require_role(actor: Actor, action: Action, team_id: int | None = None) -> None:
    """`require` without the factor, for a route whose action narrows once its body
    or its object is read (an admin's invite is the owner's): the narrower action is
    then required in full, so a refusal on role never asks for a code first."""
    if _never_for_key(actor, action):
        raise KeyNotAllowed
    if not _role_allows(actor, action, team_id):
        raise RoleNotAllowed


def require_own_change(actor: Actor) -> None:
    """A change to the actor's own place (stepping down as a monitor's contact,
    leaving a team): no role needed, but an owner or admin acts from a proven
    session there too."""
    missing = _factor_missing(actor)
    if missing is not None:
        raise missing


def _role_allows(actor: Actor, action: Action, team_id: int | None) -> bool:
    role = actor.organization_role
    if role is not None and action in ORGANIZATION_TABLE.get(role, frozenset()):
        return True
    if SCOPE[action] is not Scope.TEAM or team_id is None:
        return False
    team_role = actor.team_roles.get(team_id)
    return team_role is not None and action in TEAM_TABLE.get(team_role, frozenset())


def _factor_missing(actor: Actor) -> MfaEnrollmentRequired | MfaRequired | None:
    """The one rule of docs/adr/0056-mfa.md (Q2): an owner or admin takes no action
    from a session that has not proven their second factor, in a team they lead
    too. Keys and other roles are not asked."""
    if actor.factor is None or not role_needs_second_factor(actor.organization_role):
        return None
    if actor.factor is SecondFactor.NOT_ENROLLED:
        return MfaEnrollmentRequired()
    if actor.factor is SecondFactor.NOT_PROVEN:
        return MfaRequired()
    return None


def _never_for_key(actor: Actor, action: Action) -> bool:
    return actor.key_kind is not None and action in KEY_RULES[actor.key_kind].never
