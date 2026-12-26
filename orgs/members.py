"""Memberships: who is an active member of which organization, with which role. No
HTTP in here.

Every service that changes people takes the organization's row lock first, then
invite rows, then membership rows by ascending id, then, in the organization's
schema, the team's row and the team membership rows, and checks the caller's role
again after the organization's lock (docs/adr/0040, docs/adr/0034)."""

import logging
import uuid
from datetime import datetime

from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone
from psycopg import sql

from accounts.mfa import with_second_factor
from accounts.models import User, session_is_open
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target

from . import policy
from .errors import (
    MemberNotFound,
    NoActiveMemberWithEmail,
    NotAnActiveMember,
    NotTransferable,
    OwnerRoleFixed,
    RoleNotAllowed,
)
from .models import INVITE_ROLES, Invite, Membership, Organization
from .tenancy import current_schema, in_organization, in_schema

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
    """The user's active membership in the organization of this schema, in an
    organization that is not deleted, with the user and the organization, while the
    user's session `session_id` is open at `now`, and where that session stands
    with a second factor (accounts.mfa.state_of): one query, the session joined."""
    open_session = (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(
            user_id=user_id,
            organization__schema_name=schema,
            organization__deleted_at__isnull=True,
        )
        .filter(session_is_open(session_id, now, through="user__sessions__"))
    )
    return with_second_factor(open_session, through="user__sessions__").first()


def memberships_of(user: User) -> QuerySet[Membership]:
    """The user's active memberships with their organizations, by name, in
    organizations that are not deleted: one query. What the user holds is
    roles_held_by."""
    return (
        Membership.objects.active()
        .select_related("organization")
        .filter(user=user, organization__deleted_at__isnull=True)
        .order_by("organization__name", "organization__slug")
    )


def roles_held_by(user: User) -> list[str]:
    """The user's role in each organization they belong to, a deleted one too: its
    memberships come back with its restore (docs/adr/0061)."""
    return list(
        Membership.objects.active().filter(user=user).values_list("role", flat=True)
    )


def require_active_member(
    membership_id: int, field: str = "contact_id", *, lock: bool = False
) -> Membership:
    """The membership, with its user and organization, if it is active in the
    organization the connection is in; NotAnActiveMember on `field` otherwise.
    `lock`: it cannot end before the caller's transaction does, so what is stored
    about it is there for its end to clear. Taken before any monitor's row, as the
    end of a membership takes them.

    Tenant rows reference memberships without a database constraint (no foreign key
    crosses schemas), so every service that stores one calls this first.
    """
    if lock:
        _lock_for_share("memberships", membership_id)
    membership = (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(pk=membership_id, organization__schema_name=current_schema())
        .first()
        if in_organization()
        else None
    )
    if membership is None:
        raise NotAnActiveMember(membership_id, field)
    return membership


def _lock_for_share(table: str, pk: int) -> None:
    """Readers of the row do not wait for each other; whoever changes it waits for
    them. Django's select_for_update has no FOR SHARE."""
    assert connection.in_atomic_block, "a lock lasts one transaction"
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT FROM {} WHERE id = %s FOR SHARE").format(
                sql.Identifier(table)
            ),
            [pk],
        )


def hold_active_account(user_id: int) -> bool:
    """Whether the account is active, and it stays so until the transaction ends: a
    deactivation refuses an owner, so whoever makes someone one, or brings back
    their organization, holds their account first. After the organization's row."""
    _lock_for_share("users", user_id)
    return User.objects.filter(pk=user_id, is_active=True).exists()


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


def lock_organization_if_any(org_id: int) -> Organization | None:
    """As lock_organization, or None for an organization whose row was dropped
    before the lock was granted."""
    assert connection.in_atomic_block, "a lock lasts one transaction"
    org: Organization | None = (
        Organization.objects.select_for_update().filter(pk=org_id).first()
    )
    return org


def read_again(caller: Membership) -> Membership:
    """The caller's membership read again, after the organization's lock: the
    roles of an Actor made from it are the ones that hold. One gone meanwhile may
    do nothing."""
    return read_again_by_id(caller.pk)


def read_again_by_id(membership_id: int) -> Membership:
    fresh = Membership.objects.active().filter(pk=membership_id).first()
    if fresh is None:
        raise RoleNotAllowed
    return fresh


def lock_this_organization() -> Organization:
    """lock_organization() for the organization whose schema the connection is in:
    for an actor that may be an API key, which has no membership to name it."""
    assert connection.in_atomic_block, "a lock lasts one transaction"
    return Organization.objects.select_for_update().get(schema_name=current_schema())


def again(actor: policy.Actor) -> tuple[policy.Actor, int | None]:
    """The actor read again after the organization's lock, with whose account it
    is for the logs: a person's roles as they hold now. A key's role never changes,
    and it has no account; a key revoked meanwhile finishes the request it is in,
    as any request does."""
    if actor.membership_id is None:
        return actor, None
    fresh = read_again_by_id(actor.membership_id)
    assert actor.factor is not None
    return policy.Actor.of(fresh, actor.factor), fresh.user_id


def key_ids_of(actor: policy.Actor) -> dict[str, int]:
    """What a log line adds for a change made with an API key."""
    return {} if actor.key_id is None else {"api_key_id": actor.key_id}


def require_again(
    caller: Membership, action: policy.Action, factor: policy.SecondFactor
) -> Membership:
    """`action` checked on the caller read again: a role changed since the
    request's own check is caught. `factor`: where the caller's session stands."""
    fresh = read_again(caller)
    policy.require(policy.Actor.of(fresh, factor), action)
    return fresh


def role_again(
    caller: Membership, action: policy.Action, factor: policy.SecondFactor
) -> Membership:
    """`require_again` without the factor: the caller's service narrows the action
    next and requires the narrower one in full (`policy.require_role`)."""
    fresh = read_again(caller)
    policy.require_role(policy.Actor.of(fresh, factor), action)
    return fresh


def active_member_with_email(email: str, *, lock: bool = False) -> Membership:
    """The active member with this email of the organization the connection is in,
    with their account and the organization; NoActiveMemberWithEmail otherwise.
    `lock`: as require_active_member's."""
    membership = (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(
            organization__schema_name=current_schema(),
            user__email=User.objects.normalize_email(email),
        )
        .first()
        if in_organization()
        else None
    )
    if membership is None:
        raise NoActiveMemberWithEmail
    if lock:
        try:
            return require_active_member(membership.pk, lock=True)
        except NotAnActiveMember:
            raise NoActiveMemberWithEmail from None
    return membership


def log_change(
    action: str,
    actor_id: int | None,
    target: str,
    org: Organization,
    **fields: int | str | list[int],
) -> None:
    """One line per change, who did what to what, where, with the ids of what it
    changed and any field to filter on. Never a token. The audit log's entry is the
    record; the line is for whoever reads the logs."""
    log.info(
        "%s: %s",
        action,
        target,
        extra={
            "actor_id": actor_id,
            "action": action,
            "target": target,
            **fields,
            "organization_id": str(org.public_id),
            "organization": org.slug,
        },
    )


def change_role(
    caller: Membership,
    pk: int,
    role: Membership.Role,
    now: datetime | None = None,
    *,
    factor: policy.SecondFactor,
) -> Membership:
    """Make a member an admin, or an admin a member; the same role again changes
    nothing. A demoted admin's pending invites are revoked with it: they were made
    with a power the person no longer has."""
    if role not in INVITE_ROLES:
        raise OwnerRoleFixed
    now = now or timezone.now()
    with transaction.atomic():
        org = lock_organization(caller.organization_id)
        actor = require_again(caller, policy.Action.SET_ADMIN, factor)
        target = members_of(org).filter(pk=pk).first()
        if target is None:
            raise MemberNotFound(pk)
        if target.role == Membership.Role.OWNER:
            raise OwnerRoleFixed
        if target.role == role:
            return target
        before: dict[str, object] = {"role": target.role}
        after: dict[str, object] = {"role": role}
        revoked: list[tuple[int, str]] = []
        if role == Membership.Role.MEMBER:
            revoked = revoke(
                Invite.objects.pending(now).filter(
                    organization=org, created_by_id=target.user_id
                ),
                now,
            )
            after["invites_revoked"] = [pk for pk, _ in revoked]
        Membership.objects.filter(pk=target.pk).update(role=role)
        promoted = role == Membership.Role.ADMIN
        with in_schema(org.schema_name):
            audit.record(
                policy.Actor.of(actor, factor),
                Audited.MEMBER_PROMOTED if promoted else Audited.MEMBER_DEMOTED,
                Target.member(target),
                before,
                after,
                subject=target,
            )
            record_revoked_with(revoked, now)
        target.role = role
    log_change(
        "member_role_changed",
        actor.user_id,
        f"membership {target.pk} to {role}, {len(revoked)} invites revoked",
        org,
    )
    return target


def transfer_ownership(
    caller: Membership,
    membership_id: int,
    now: datetime | None = None,
    *,
    factor: policy.SecondFactor,
) -> Membership:
    """The organization handed to another active admin, who answers as its owner;
    the owner becomes an admin. Their pending admin invites are revoked with it:
    they were made with a power the former owner no longer has. Their member
    invites, contacts and places in teams stay."""
    now = now or timezone.now()
    with transaction.atomic():
        org = lock_organization(caller.organization_id)
        actor = require_again(caller, policy.Action.TRANSFER_OWNERSHIP, factor)
        revoked = revoke(
            Invite.objects.pending(now).filter(
                organization=org,
                created_by_id=actor.user_id,
                role=Membership.Role.ADMIN,
            ),
            now,
        )
        # User.delete() empties user_id without the organization's lock.
        locked = {
            membership.pk: membership
            for membership in Membership.objects.select_for_update()
            .filter(organization=org, pk__in=[actor.pk, membership_id])
            .order_by("pk")
        }
        owner = locked.get(actor.pk)
        if (
            owner is None
            or owner.user_id is None
            or owner.role != Membership.Role.OWNER
        ):
            raise RoleNotAllowed
        target = locked.get(membership_id)
        if (
            target is None
            or target.pk == owner.pk
            or target.user_id is None
            or target.removed_at is not None
            or target.role != Membership.Role.ADMIN
            or not hold_active_account(target.user_id)
        ):
            raise NotTransferable
        # Demoted first: uq_membership_one_owner is checked at each statement.
        Membership.objects.filter(pk=owner.pk).update(role=Membership.Role.ADMIN)
        Membership.objects.filter(pk=target.pk).update(role=Membership.Role.OWNER)
        new_owner = members_of(org).get(pk=target.pk)
        assert actor.user is not None and new_owner.user is not None
        with in_schema(org.schema_name):
            audit.record(
                policy.Actor.of(actor, factor),
                Audited.OWNERSHIP_TRANSFERRED,
                Target.organization(),
                {"owner": actor.user.email},
                {
                    "owner": new_owner.user.email,
                    "invites_revoked": [pk for pk, _ in revoked],
                },
                subject=new_owner,
            )
            record_revoked_with(revoked, now)
    log_change(
        "ownership_transferred",
        actor.user_id,
        f"membership {target.pk}, {len(revoked)} admin invites revoked",
        org,
        previous_owner_membership_id=owner.pk,
        owner_membership_id=target.pk,
        invites_revoked=len(revoked),
    )
    return new_owner


def revoke(pending: QuerySet[Invite], now: datetime) -> list[tuple[int, str]]:
    """The invites revoked, with their emails, by id. Under the organization's lock:
    no invite is made, used or revoked between the read and the UPDATE."""
    revoked = list(pending.order_by("pk").values_list("pk", "email"))
    Invite.objects.filter(pk__in=[pk for pk, _ in revoked]).update(revoked_at=now)
    return revoked


def record_revoked_with(revoked: list[tuple[int, str]], now: datetime) -> None:
    """Pulse's own entries for the invites a change revoked with it (docs/adr/0044):
    the same request id as the change's."""
    audit.record_consequences(
        Audited.INVITE_REVOKED,
        [
            audit.Consequence(
                Target("invite", pk), {"revoked_at": None}, {"revoked_at": now}, email
            )
            for pk, email in revoked
        ],
    )


def record_revoked(actor: audit.Acting, pk: int, email: str, now: datetime) -> None:
    """The caller is in the invite's organization's schema."""
    audit.record(
        actor,
        Audited.INVITE_REVOKED,
        Target("invite", pk),
        {"revoked_at": None},
        {"revoked_at": now},
        subject=email,
    )
