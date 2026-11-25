"""The role table: what each role in an organization may do. No other code decides by
role. Why these roles and this shape: docs/adr/0031."""

from enum import StrEnum

from .errors import RoleNotAllowed
from .models import Membership

Role = Membership.Role


class Action(StrEnum):
    # Monitors. A member reaches only the monitors assigned to them.
    MANAGE_EVERY_MONITOR = "manage_every_monitor"
    CREATE_MONITOR_FOR_OTHERS = "create_monitor_for_others"
    ASSIGN_MONITOR = "assign_monitor"
    LIST_UNASSIGNED_MONITORS = "list_unassigned_monitors"
    RELEASE_OWN_MONITOR = "release_own_monitor"
    # People.
    SEE_MEMBERS = "see_members"
    INVITE_MEMBER = "invite_member"
    REVOKE_MEMBER_INVITE = "revoke_member_invite"
    REMOVE_MEMBER = "remove_member"
    INVITE_ADMIN = "invite_admin"
    REVOKE_ADMIN_INVITE = "revoke_admin_invite"
    PROMOTE_MEMBER = "promote_member"
    DEMOTE_ADMIN = "demote_admin"
    REMOVE_ADMIN = "remove_admin"
    TRANSFER_OWNERSHIP = "transfer_ownership"
    # The organization.
    DELETE_ORGANIZATION = "delete_organization"
    RESTORE_ORGANIZATION = "restore_organization"
    CHANGE_STATUS_ORIGINS = "change_status_origins"


# The owner's alone. Making or unmaking admins: an admin who could would make a
# new admin in two steps, an invite and a promotion. Transfer, delete, restore:
# the organization itself, which the one owner answers for.
_OWNER_ONLY = frozenset(
    {
        Action.INVITE_ADMIN,
        Action.REVOKE_ADMIN_INVITE,
        Action.PROMOTE_MEMBER,
        Action.DEMOTE_ADMIN,
        Action.REMOVE_ADMIN,
        Action.TRANSFER_OWNERSHIP,
        Action.DELETE_ORGANIZATION,
        Action.RESTORE_ORGANIZATION,
    }
)
_MEMBER = frozenset({Action.RELEASE_OWN_MONITOR})

TABLE: dict[str, frozenset[Action]] = {
    Role.OWNER: frozenset(Action),
    Role.ADMIN: frozenset(Action) - _OWNER_ONLY,
    Role.MEMBER: _MEMBER,
}


def allows(role: str, action: Action) -> bool:
    """Whether `role` may do `action`. A role not in the table may do nothing."""
    return action in TABLE.get(role, frozenset())


def require(membership: Membership, action: Action) -> None:
    """RoleNotAllowed, a 403, unless the membership's role allows the action."""
    if not allows(membership.role, action):
        raise RoleNotAllowed
