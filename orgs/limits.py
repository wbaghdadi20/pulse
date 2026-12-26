"""Every limit an organization has, read in one place (docs/adr/0039). Today each
organization has the defaults; values stored per organization come later, behind
limits_of()."""

from dataclasses import dataclass
from typing import Literal, TypeAlias

from core.errors import LimitReached

from .models import Organization

LimitName: TypeAlias = Literal[  # noqa: UP040
    "max_api_keys",
    "api_key_requests_per_minute",
    "organization_requests_per_minute",
    "emails_per_hour",
    "invite_resends_per_hour",
    "concurrent_deliveries",
    "deliveries_per_hour",
    "destination_pings_per_minute",
    "destination_pings_per_hour",
    "manual_retries_per_hour",
    "max_organization_destinations",
    "max_personal_destinations",
    "max_monitor_destinations",
    "max_organization_routes",
    "max_personal_routes",
    "max_monitor_routes",
    "max_tags",
    "max_monitor_tags",
]


@dataclass(frozen=True)
class Limits:
    # API keys not revoked.
    max_api_keys: int = 50
    # Requests a minute made with one key, and with every key of the organization.
    api_key_requests_per_minute: int = 120
    organization_requests_per_minute: int = 600
    # Messages sent for the organization in the last hour (core/mail.py).
    emails_per_hour: int = 100
    # Resends of one invite in a clock hour (orgs/invites.py).
    invite_resends_per_hour: int = 3
    # Deliveries being sent at once, and attempts started in the last hour
    # (notifications/deliveries.py).
    concurrent_deliveries: int = 2
    deliveries_per_hour: int = 600
    # Tests of one destination asked for, in a clock minute and a clock hour
    # (notifications/ping.py); the one at its creation is not counted.
    destination_pings_per_minute: int = 1
    destination_pings_per_hour: int = 10
    # Deliveries sent again by hand in a clock hour, every destination's together
    # (notifications/resend.py).
    manual_retries_per_hour: int = 60
    # Destinations not deleted, by layer: at most 50 for one incident (docs/adr/0070).
    max_organization_destinations: int = 40
    max_personal_destinations: int = 5
    max_monitor_destinations: int = 5
    # Alert routes, by layer.
    max_organization_routes: int = 200
    max_personal_routes: int = 10
    max_monitor_routes: int = 10
    max_tags: int = 100
    max_monitor_tags: int = 20


def limits_of(organization: Organization) -> Limits:
    return Limits()


def require_below(organization: Organization, name: LimitName, current: int) -> None:
    """LimitReached when `current` is already at the organization's limit `name`."""
    value: int = getattr(limits_of(organization), name)
    if current >= value:
        raise LimitReached(name, value)
