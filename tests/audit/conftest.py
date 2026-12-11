from typing import Any

from rest_framework.test import APIClient

from accounts.models import User
from audit.models import AuditEvent
from orgs.models import Membership
from tests.conftest import client_for, membership_of
from tests.core.conftest import logged  # noqa: F401

REQUEST_ID = "req-audit-1"

# What every entry holds, without its id and time.
FIELDS = (
    "actor_id",
    "actor_email",
    "actor_role",
    "actor_team_role",
    "action",
    "target_type",
    "target_id",
    "subject_email",
    "changes",
    "request_id",
)


def entries() -> list[dict[str, Any]]:
    """The audit log of the organization the connection is in, oldest first."""
    return list(AuditEvent.objects.order_by("id").values(*FIELDS))


def only_entry() -> dict[str, Any]:
    (entry,) = entries()
    return entry


def actor_of(entry: dict[str, Any]) -> tuple[Any, ...]:
    return (
        entry["actor_id"],
        entry["actor_email"],
        entry["actor_role"],
        entry["actor_team_role"],
    )


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    """An account and its membership in the organization the connection is in."""
    return membership_of(User.objects.create_user(email), role=role)


def as_(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)
