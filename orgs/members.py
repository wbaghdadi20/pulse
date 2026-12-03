"""Memberships: who is an active member of which organization. No HTTP in here."""

import uuid
from datetime import datetime

from django.db.models import QuerySet

from accounts.models import User, session_is_open

from .errors import NotAnActiveMember
from .models import Membership, Organization
from .tenancy import current_schema, in_organization


def add_member(org: Organization, user: User, role: Membership.Role) -> Membership:
    return Membership.objects.create(organization=org, user=user, role=role)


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
