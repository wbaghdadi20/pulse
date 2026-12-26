"""The end of a membership: removed by the owner or an admin, left, or ended by an
operator's deactivation of the account. No HTTP in here.

One transaction ends it with everything that names it: the pending invites the person
made and those made to their email, the monitors they are the contact of, their places
in teams. Locks in the order of orgs/members.py, the monitors by id after the
membership. How much one transaction does, and why it is not split: docs/adr/0014,
amended 2026-12-26."""

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Consequence, Target
from core.db import delete_at_once
from monitors.models import Monitor
from teams.models import TeamMember

from . import members, policy, services
from .errors import (
    MemberNotFound,
    OrganizationGone,
    OwnerMustTransfer,
    RemoveOneself,
)
from .models import DeleteReason, Invite, Membership, Organization
from .policy import Action, Actor, SecondFactor, Use
from .tenancy import in_public, in_schema


def remove_member(
    caller: Membership, pk: int, *, recent_password: bool, factor: SecondFactor
) -> None:
    """An active member out of the organization. An admin's removal needs more than
    a member's, known once the membership is read."""
    with transaction.atomic():
        org = _lock(caller)
        fresh = members.role_again(caller, Action.REMOVE_MEMBER, factor)
        actor = Actor.of(fresh, factor)
        target = members.members_of(org).filter(pk=pk).first()
        if target is None:
            raise MemberNotFound(pk)
        if target.pk == fresh.pk:
            raise RemoveOneself
        removal = (
            Action.REMOVE_ADMIN
            if target.role == Membership.Role.ADMIN
            else Action.REMOVE_MEMBER
        )
        policy.require(actor, removal)
        policy.require_recent_password(removal, Use.DELETE, recent=recent_password)
        if target.role == Membership.Role.OWNER:
            raise OwnerMustTransfer
        end = _end(org, target, actor, Audited.MEMBER_REMOVED, fresh.user_id)
    _log("member_removed", end, fresh.user_id)


def leave(caller: Membership, *, recent_password: bool, factor: SecondFactor) -> None:
    """The caller out of the organization. The owner is the last to leave, which
    deletes it: their membership does not end, so a restore finds its owner."""
    with transaction.atomic():
        org = _lock(caller)
        fresh = members.members_of(org).filter(pk=caller.pk).first()
        if fresh is None:
            raise OrganizationGone
        actor = Actor.of(fresh, factor)
        policy.require_own_change(actor)
        if fresh.role == Membership.Role.OWNER:
            if members.members_of(org).exclude(pk=fresh.pk).exists():
                raise OwnerMustTransfer
            policy.require_recent_password(
                Action.DELETE_ORGANIZATION, Use.DELETE, recent=recent_password
            )
            services.delete_organization(
                fresh, factor=factor, reason=DeleteReason.LAST_MEMBER_LEFT
            )
            return
        end = _end(org, fresh, actor, Audited.MEMBER_LEFT, fresh.user_id)
    _log("member_left", end, fresh.user_id)


def end_for_deactivation(membership_id: int) -> str | None:
    """The slug of the organization where this membership of a deactivated account
    ended, or None if it already had. In a deleted organization too: it could be
    restored. Its owner's as well, whose account nobody can log in to."""
    with in_public(), transaction.atomic():
        membership = Membership.objects.filter(pk=membership_id).first()
        org = (
            None
            if membership is None
            else members.lock_organization_if_any(membership.organization_id)
        )
        # Read again under the lock: a removal, or the purge, may have come first.
        membership = Membership.objects.filter(
            pk=membership_id, removed_at__isnull=True
        ).first()
        if org is None or membership is None:
            return None
        end = _end(org, membership, audit.SYSTEM, Audited.MEMBER_DEACTIVATED, None)
    _log("member_deactivated", end, None)
    return str(org)


def _lock(caller: Membership) -> Organization:
    org = members.lock_organization(caller.organization_id)
    if org.deleted_at is not None:
        raise OrganizationGone
    return org


@dataclass(frozen=True)
class _Ended:
    organization: Organization
    membership_id: int
    monitor_ids: list[int]
    team_ids: list[int]
    invites_revoked: int


def _end(
    org: Organization,
    membership: Membership,
    by: audit.Acting,
    action: Audited,
    removed_by_id: int | None,
) -> _Ended:
    now = timezone.now()
    user = membership.user
    assert user is not None  # nothing ends the membership of a deleted account
    invites = members.revoke(
        # Those made to them too: a second one would let them back in.
        Invite.objects.pending(now).filter(
            Q(created_by=user) | Q(email=User.objects.normalize_email(user.email)),
            organization=org,
        ),
        now,
    )
    # Waits for whoever is storing it as a contact (require_active_member's lock):
    # what they stored is read below.
    Membership.objects.select_for_update().get(pk=membership.pk)
    Membership.objects.filter(pk=membership.pk).update(
        removed_at=now, removed_by_id=removed_by_id, user=None, former_user=user
    )
    with in_schema(org.schema_name):
        monitors = _clear_as_contact(membership.pk)
        places = list(
            TeamMember.objects.filter(membership_id=membership.pk)
            .order_by("team_id")
            .values_list("team_id", "role")
        )
        delete_at_once(TeamMember.objects.filter(membership_id=membership.pk))
        teams = [team_id for team_id, _ in places]
        audit.record(
            by,
            action,
            Target.member(membership),
            {"removed_at": None},
            {
                "removed_at": now,
                "monitors_cleared": monitors,
                "teams_ended": teams,
                "invites_revoked": [pk for pk, _ in invites],
            },
            subject=membership,
        )
        audit.record_consequences(
            Audited.MONITOR_CONTACT_CLEARED,
            [
                Consequence(
                    Target("monitor", pk),
                    {"contact_id": membership.pk},
                    {"contact_id": None},
                    membership,
                )
                for pk in monitors
            ],
        )
        audit.record_consequences(
            Audited.TEAM_MEMBER_REMOVED,
            [
                Consequence(Target.team(team_id), {"role": role}, {}, membership)
                for team_id, role in places
            ],
        )
        members.record_revoked_with(invites, now)
    return _Ended(org, membership.pk, monitors, teams, len(invites))


def _clear_as_contact(membership_id: int) -> list[int]:
    """Deleted monitors too: a restored one's contact is an active member or nobody
    (docs/adr/0048)."""
    theirs = Monitor.all_objects.filter(contact_id=membership_id)
    monitors = list(
        theirs.select_for_update(no_key=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    theirs.update(contact=None)
    return monitors


def _log(action: str, end: _Ended, actor_id: int | None) -> None:
    members.log_change(
        action,
        actor_id,
        f"membership {end.membership_id}, {len(end.monitor_ids)} monitors without a "
        f"contact, {len(end.team_ids)} teams, {end.invites_revoked} invites revoked",
        end.organization,
        membership_id=end.membership_id,
        monitor_ids=end.monitor_ids,
        team_ids=end.team_ids,
    )
