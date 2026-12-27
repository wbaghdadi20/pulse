"""What in an organization needs its owner or an admin, as GET /t/<slug>/ says it."""

from typing import TypedDict

from notifications import services as notifications


class OrganizationWarning(TypedDict):
    code: str
    detail: str


NO_ACTIVE_DESTINATION: OrganizationWarning = {
    "code": "no_active_destination",
    "detail": "No active destination: alerts of new incidents reach nobody.",
}


def of_this_organization() -> list[OrganizationWarning]:
    """Of the organization whose schema the connection is in."""
    return [] if notifications.has_active_destination() else [NO_ACTIVE_DESTINATION]
