"""What an organization's audit log records (docs/adr/0044). A ticket that adds a
change adds its action here; tests/audit/test_guard.py holds every value to a
service that writes it."""

from enum import StrEnum


class Action(StrEnum):
    ORGANIZATION_CREATED = "organization.created"
    OWNERSHIP_TRANSFERRED = "organization.ownership_transferred"
    ORGANIZATION_DELETED = "organization.deleted"
    ORGANIZATION_RESTORED = "organization.restored"
    MEMBER_JOINED = "member.joined"
    MEMBER_PROMOTED = "member.promoted"
    MEMBER_DEMOTED = "member.demoted"
    INVITE_CREATED = "invite.created"
    INVITE_REVOKED = "invite.revoked"
    INVITE_RESENT = "invite.resent"
    TEAM_CREATED = "team.created"
    TEAM_UPDATED = "team.updated"
    TEAM_DELETED = "team.deleted"
    TEAM_MEMBER_ADDED = "team.member_added"
    TEAM_MEMBER_ROLE_CHANGED = "team.member_role_changed"
    TEAM_MEMBER_REMOVED = "team.member_removed"
    TEAM_MEMBER_LEFT = "team.member_left"
    MONITOR_CREATED = "monitor.created"
    MONITOR_UPDATED = "monitor.updated"
    MONITOR_MOVED = "monitor.moved"
    MONITOR_DELETED = "monitor.deleted"
    MONITOR_RESTORED = "monitor.restored"
    MONITOR_PURGED = "monitor.purged"
    MONITOR_CONTACT_SET = "monitor.contact_set"
    MONITOR_CONTACT_CLEARED = "monitor.contact_cleared"
    INCIDENT_OPENED = "incident.opened"
    API_KEY_CREATED = "api_key.created"
    API_KEY_REVOKED = "api_key.revoked"
    DESTINATION_CREATED = "destination.created"
    DESTINATION_UPDATED = "destination.updated"
    DESTINATION_DELETED = "destination.deleted"
    DESTINATION_RESTORED = "destination.restored"
    DESTINATION_PURGED = "destination.purged"
    DELIVERY_RETRIED = "delivery.retried"
    ROUTE_CREATED = "route.created"
    ROUTE_UPDATED = "route.updated"
    ROUTE_DELETED = "route.deleted"
    TAG_CREATED = "tag.created"
    TAG_UPDATED = "tag.updated"
    TAG_DELETED = "tag.deleted"


ONLY_WHEN_CHANGED = frozenset(
    {
        Action.OWNERSHIP_TRANSFERRED,
        Action.MEMBER_PROMOTED,
        Action.MEMBER_DEMOTED,
        Action.TEAM_UPDATED,
        Action.TEAM_MEMBER_ROLE_CHANGED,
        Action.MONITOR_UPDATED,
        Action.MONITOR_MOVED,
        Action.MONITOR_CONTACT_SET,
        Action.MONITOR_CONTACT_CLEARED,
        Action.DESTINATION_UPDATED,
        Action.ROUTE_UPDATED,
        Action.TAG_UPDATED,
    }
)
