"""Every limit an organization has, read in one place (docs/adr/0039). Today each
organization has the defaults; values stored per organization come later, behind
limits_of()."""

from dataclasses import dataclass
from typing import Literal, TypeAlias

from core.errors import LimitReached

from .models import Organization

LimitName: TypeAlias = Literal[  # noqa: UP040
    "max_api_keys", "api_key_requests_per_minute", "organization_requests_per_minute"
]


@dataclass(frozen=True)
class Limits:
    # API keys not revoked.
    max_api_keys: int = 50
    # Requests a minute made with one key, and with every key of the organization.
    api_key_requests_per_minute: int = 120
    organization_requests_per_minute: int = 600


def limits_of(organization: Organization) -> Limits:
    return Limits()


def require_below(organization: Organization, name: LimitName, current: int) -> None:
    """LimitReached when `current` is already at the organization's limit `name`."""
    value: int = getattr(limits_of(organization), name)
    if current >= value:
        raise LimitReached(name, value)
