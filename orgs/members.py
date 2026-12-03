"""Memberships: who is an active member of which organization, with which role. No
HTTP in here.

Every service that changes people takes the organization's row lock first, then
invite rows, then membership rows by ascending id, and checks the caller's role
again after the lock (docs/adr/0040)."""

import logging
import uuid
from datetime import datetime

from django.db import connection
from django.db.models import QuerySet

from accounts.models import User, session_is_open

from . import policy
from .errors import NotAnActiveMember, RoleNotAllowed
from .models import Membership, Organization
from .tenancy import current_schema, in_organization

log = logging.getLogger(__name__)


def add_member(
    org: Organization,
    user: User,
    role: Membership.Role,
    invited_by_id: int | None = None,
) -> Membership:
    return Membership.objects.create(
        organization=org, user=user, role=role, invited_by_id=invited_by_id
    )


def active_membership(
    user_id: int, schema: str, session_id: uuid.UUID, now: datetime
) -> Membership | None:
    """The user's active membership in the organization of this schema, with the user
    and the organization, while the user's session `session_id` is open at `now`: one
    query, the session joined."""
    return (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(user_id=user_id, organization__schema_name=schema)
        .filter(session_is_open(session_id, now, through="user__sessions__"))
        .first()
    )


def memberships_of(user: User) -> QuerySet[Membership]:
    """The user's active memberships with their organizations, by name: one query."""
    return (
        Membership.objects.active()
        .select_related("organization")
        .filter(user=user)
        .order_by("organization__name", "organization__slug")
    )


def require_active_member(membership_id: int) -> Membership:
    """The membership, with its user and organization, if it is active in the
    organization the connection is in; NotAnActiveMember otherwise.

    Tenant rows reference memberships without a database constraint (no foreign key
    crosses schemas), so every service that stores one calls this first.
    """
    membership = (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(pk=membership_id, organization__schema_name=current_schema())
        .first()
        if in_organization()
        else None
    )
    if membership is None:
        raise NotAnActiveMember(membership_id)
    return membership


def members_of(org: Organization) -> QuerySet[Membership]:
    """The organization's active members with their accounts and inviters, by id."""
    return (
        Membership.objects.active()
        .select_related("user", "invited_by")
        .filter(organization=org)
        .order_by("pk")
    )


def lock_organization(org_id: int) -> Organization:
    """The organization's row, locked until the transaction ends: changes to its
    people take turns, and a role read after this is the one that holds."""
    assert connection.in_atomic_block, "a lock lasts one transaction"
    return Organization.objects.select_for_update().get(pk=org_id)


def require_again(caller: Membership, action: policy.Action) -> Membership:
    """The caller's membership read again, after the organization's lock, and
    `action` checked on it: a role changed since the request's own check is caught.
    One gone meanwhile may do nothing."""
    fresh = Membership.objects.active().filter(pk=caller.pk).first()
    if fresh is None:
        raise RoleNotAllowed
    policy.require(policy.Actor.of(fresh), action)
    return fresh


def log_change(
    action: str, actor_id: int | None, target: str, org: Organization
) -> None:
    """Until "Audit recording": one line per change, who did what to what, where.
    Never a token."""
    log.info(
        "%s: %s",
        action,
        target,
        extra={
            "actor_id": actor_id,
            "action": action,
            "target": target,
            "organization_id": str(org.public_id),
            "organization": org.slug,
        },
    )
