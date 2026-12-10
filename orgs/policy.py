"""The role table: what each role may do, in the organization and in a team. No other
code decides by role. Why two scopes and these rows: docs/adr/0035."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, StrEnum
from functools import cached_property

from teams.models import TeamMember, TeamRole

from .errors import RoleNotAllowed
from .models import Membership, MembershipRole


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
    TRANSFER_OWNERSHIP = "transfer_ownership"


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
    Action.TRANSFER_OWNERSHIP: Scope.ORGANIZATION,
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
    {Action.INVITE_ADMIN, Action.SET_ADMIN, Action.TRANSFER_OWNERSHIP}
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
    """Who acts, as the table sees them: a membership or, later, an API key. A team
    key has no organization role."""

    organization_role: str | None
    team_roles: Mapping[int, str]
    membership_id: int | None
    key_id: int | None = None

    def __post_init__(self) -> None:
        if (self.membership_id is None) == (self.key_id is None):
            raise ValueError("An actor is one membership or one key.")

    @classmethod
    def of(cls, membership: Membership) -> Actor:
        return cls(membership.role, _TeamRolesOf(membership.pk), membership.pk)


def allows(actor: Actor, action: Action, team_id: int | None = None) -> bool:
    """The organization role first; for a team action on a known team, then the
    actor's role in that team. A team action asked without its team is decided by
    the organization role alone, so the mistake refuses rather than allows."""
    role = actor.organization_role
    if role is not None and action in ORGANIZATION_TABLE.get(role, frozenset()):
        return True
    if SCOPE[action] is not Scope.TEAM or team_id is None:
        return False
    team_role = actor.team_roles.get(team_id)
    return team_role is not None and action in TEAM_TABLE.get(team_role, frozenset())


def require(actor: Actor, action: Action, team_id: int | None = None) -> None:
    if not allows(actor, action, team_id):
        raise RoleNotAllowed
