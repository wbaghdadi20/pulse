"""Organizations the operator creates: no member, and an invitation for the first owner,
who sets their own password by accepting it. Until then the organization is
unclaimed: the operator may issue a new invitation, or drop it (docs/adr/0049). In
public, no HTTP: the management commands call these."""

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TypedDict

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.utils import timezone
from psycopg import sql

from accounts.models import User
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import check_at_each_statement, delete_at_once
from core.errors import InvalidInputError

from . import invites, lookup, members, operator_log
from .errors import NoOwnerInvite, OrganizationClaimed, UnknownOrganization
from .invites import NewInvite
from .models import NAME_MAX_LENGTH, Invite, Membership, Organization
from .operator_log import OperatorAction
from .services import bounded_lock_waits, check_slug, create_organization
from .tenancy import in_public, in_schema


class Operator(TypedDict):
    """Who ran an act, for the operator log: the name given, and the login."""

    operator: str
    ran_by: str


@dataclass(frozen=True)
class Onboarded:
    organization: Organization
    invite: NewInvite


@dataclass(frozen=True)
class DropPlan:
    """What dropping an unclaimed organization removes, and whether it did."""

    slug: str
    public_id: uuid.UUID
    schema_name: str
    invites: int
    dropped: bool = False


def create_with_owner_invite(
    name: str,
    slug: str,
    owner_email: str,
    *,
    operator: str,
    ran_by: str,
    now: datetime | None = None,
) -> Onboarded:
    """The organization, its schema, and its owner's invitation; all of it, or none.
    Its log starts as a signup's does, by system: operators are not members."""
    name = _checked_name(name)
    email = _checked_email(owner_email)
    check_slug(slug)
    now = now or timezone.now()
    with in_public(), transaction.atomic():
        org = create_organization(name, slug, by=operator, ran_by=ran_by)
        new = invites.create_owner_invite(org, email, now)
        with in_schema(org.schema_name):
            audit.record(
                audit.SYSTEM,
                Audited.ORGANIZATION_CREATED,
                Target.organization(),
                after={"name": org.name, "slug": org.slug},
            )
            _record_invited(new.invite)
        _record_issued(new.invite, operator, ran_by)
    _log_issued(new.invite, org)
    return Onboarded(org, new)


def reissue_owner_invite(
    slug: str, *, operator: str, ran_by: str, now: datetime | None = None
) -> NewInvite:
    """A new owner invitation for the email of the last one, which stops working:
    for a token lost or expired before anyone joined."""
    now = now or timezone.now()
    with in_public(), transaction.atomic(), bounded_lock_waits():
        org = _locked(slug)
        if is_claimed(org):
            raise OrganizationClaimed(
                f"{slug} already has members: its owner invites people now."
            )
        owner_invites = Invite.objects.filter(
            organization=org, role=Membership.Role.OWNER
        )
        last = owner_invites.order_by("-created_at", "-pk").first()
        if last is None:
            raise NoOwnerInvite(slug)
        alive = list(
            owner_invites.filter(used_at__isnull=True, revoked_at__isnull=True)
            .select_for_update()
            .order_by("pk")
        )
        Invite.objects.filter(pk__in=[i.pk for i in alive]).update(revoked_at=now)
        new = invites.create_owner_invite(org, last.email, now)
        with in_schema(org.schema_name):
            for old in alive:
                members.record_revoked(audit.SYSTEM, old.pk, old.email, now)
            _record_invited(new.invite)
        _record_issued(
            new.invite,
            operator,
            ran_by,
            revoked_invite_id=alive[-1].pk if alive else None,
        )
    _log_issued(new.invite, org)
    return new


def drop_unclaimed(slug: str, *, operator: str, ran_by: str, confirm: bool) -> DropPlan:
    """Without `confirm`, what would go. With it, the organization's schema, its
    release row, its invites and the row itself, at once: nobody ever joined it, so
    nothing outside Pulse knew it, and its slug is free again."""
    with in_public(), transaction.atomic(), bounded_lock_waits():
        org = _locked(slug)
        if is_claimed(org):
            raise OrganizationClaimed(
                f"{slug} has or had members: it cannot be dropped here."
            )
        plan = DropPlan(
            slug=org.slug,
            public_id=org.public_id,
            schema_name=org.schema_name,
            invites=Invite.objects.filter(organization=org).count(),
        )
        if not confirm:
            return plan
        # A membership makes the row's DELETE fail here, not at COMMIT.
        check_at_each_statement(_membership_foreign_key())
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP SCHEMA {} CASCADE")
                .format(sql.Identifier(org.schema_name))
                .as_string()
            )
            cursor.execute(
                "DELETE FROM public.schema_releases WHERE schema_name = %s",
                [org.schema_name],
            )
        delete_at_once(Organization.objects.filter(pk=org.pk))
        operator_log.record(
            operator,
            OperatorAction.ORGANIZATION_DROPPED,
            organization=org,
            changes={"name": org.name, "slug": org.slug, "public_id": org.public_id},
            ran_by=ran_by,
        )
    members.log_change(
        "organization_dropped", None, f"{org.slug}, nobody had joined", org
    )
    return replace(plan, dropped=True)


def is_claimed(org: Organization) -> bool:
    """A membership, active or ended, or a used invite: someone joined it once."""
    return (
        Membership.objects.filter(organization=org).exists()
        or Invite.objects.filter(organization=org, used_at__isnull=False).exists()
    )


def _checked_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= NAME_MAX_LENGTH or not name.isprintable():
        raise InvalidInputError(
            f"The name: 1 to {NAME_MAX_LENGTH} characters, on one line.", field="name"
        )
    return name


def _checked_email(email: str) -> str:
    try:
        validate_email(email)
    except ValidationError:
        raise InvalidInputError(
            "The owner's email is not a valid email address.", field="owner"
        ) from None
    return User.objects.normalize_email(email)


def _locked(slug: str) -> Organization:
    found = lookup.find(slug=slug)
    org = None if found is None else members.lock_organization_if_any(found.pk)
    if org is None:
        raise UnknownOrganization(slug)
    return org


def _membership_foreign_key() -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE contype = 'f'"
            " AND conrelid = 'public.memberships'::regclass"
            " AND confrelid = 'public.organizations'::regclass"
        )
        (name,) = cursor.fetchone()
    return str(name)


def _record_invited(invite: Invite) -> None:
    audit.record(
        audit.SYSTEM,
        Audited.INVITE_CREATED,
        Target.invite(invite),
        after={
            "email": invite.email,
            "role": invite.role,
            "expires_at": invite.expires_at,
        },
        subject=invite.email,
    )


def _record_issued(
    invite: Invite, operator: str, ran_by: str, revoked_invite_id: int | None = None
) -> None:
    """Never the email nor the token (docs/adr/0044)."""
    changes: dict[str, object] = {
        "invite_id": invite.pk,
        "expires_at": invite.expires_at,
    }
    if revoked_invite_id is not None:
        changes["revoked_invite_id"] = revoked_invite_id
    operator_log.record(
        operator,
        OperatorAction.OWNER_INVITE_ISSUED,
        organization=invite.organization,
        changes=changes,
        ran_by=ran_by,
    )


def _log_issued(invite: Invite, org: Organization) -> None:
    members.log_change(
        "owner_invite_issued", None, f"invite {invite.pk} as {invite.role}", org
    )
