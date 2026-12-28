"""Invites: a one-time token for one email and a role. When Pulse sends mail, the
token goes by mail to that address only, made by the mail task (docs/adr/0050);
otherwise it is shown once to the inviter, who hands it over (docs/adr/0040). Only
its sha256 is kept. No HTTP in here."""

import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import IntegrityError, connection, transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from accounts.errors import ReauthRequired
from accounts.models import User
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core import ratelimit
from core.db import violated_constraint
from core.errors import TooManyAttemptsError
from core.mail import mail_on

from . import members, policy
from .errors import (
    AlreadyAMember,
    InvalidInvite,
    InviteNotFound,
    InvitesNotMailed,
    OwnerInvitePending,
    OwnerRoleFixed,
)
from .limits import limits_of
from .models import INVITE_ROLES, Invite, InviteMailStatus, Membership, Organization
from .policy import Action
from .tenancy import in_schema, on_commit

INVITE_TTL = timedelta(days=7)

# Making or revoking an invite takes the action of the role it gives.
INVITE_ACTION = {
    Membership.Role.ADMIN: Action.INVITE_ADMIN,
    Membership.Role.MEMBER: Action.INVITE_MEMBER,
}


def new_token() -> str:
    """32 random bytes, URL-safe: 43 characters."""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class NewInvite:
    """A new invite and, when Pulse sends no mail, its token, which exists nowhere
    else: shown once. None when the token goes by mail."""

    invite: Invite
    token: str | None = field(repr=False)


def create_invite(
    caller: Membership,
    email: str,
    role: Membership.Role,
    *,
    recent_password: bool,
    factor: policy.SecondFactor,
    now: datetime | None = None,
) -> NewInvite:
    """An invite into the caller's organization. Inviting an admin also needs the
    caller's password typed recently. The same answer whether or not the email has
    an account; AlreadyAMember only for an active member here, whom the caller can
    see in the member list anyway."""
    if role not in INVITE_ROLES:
        raise OwnerRoleFixed
    now = now or timezone.now()
    email = User.objects.normalize_email(email)
    token = None if mail_on() else new_token()
    with transaction.atomic():
        org = members.lock_organization(caller.organization_id)
        actor = members.require_again(caller, INVITE_ACTION[role], factor)
        if role == Membership.Role.ADMIN and not recent_password:
            raise ReauthRequired
        if members.members_of(org).filter(user__email=email).exists():
            raise AlreadyAMember
        invite = Invite.objects.create(
            organization=org,
            email=email,
            role=role,
            token_hash=None if token is None else token_hash(token),
            created_by_id=actor.user_id,
            created_at=now,
            expires_at=now + INVITE_TTL,
            mail_status=InviteMailStatus.NOT_SENT,
        )
        with in_schema(org.schema_name):
            audit.record(
                policy.Actor.of(actor, factor),
                Audited.INVITE_CREATED,
                Target.invite(invite),
                after={"email": email, "role": role, "expires_at": invite.expires_at},
                subject=email,
            )
        if token is None:
            queue_mail(invite)
    members.log_change(
        "invite_created", actor.user_id, f"invite {invite.pk} as {role}", org
    )
    return NewInvite(invite, token)


def create_owner_invite(
    org: Organization, email: str, now: datetime | None = None
) -> NewInvite:
    """The invitation of the organization's first owner, made by no one: the
    operator's (docs/adr/0049). In the caller's transaction, which locked the
    organization or just created it, and records the change. Mailed when Pulse
    sends mail, as any invite."""
    assert connection.in_atomic_block, "the caller's transaction records it"
    now = now or timezone.now()
    token = None if mail_on() else new_token()
    try:
        with transaction.atomic():
            invite = Invite.objects.create(
                organization=org,
                email=User.objects.normalize_email(email),
                role=Membership.Role.OWNER,
                token_hash=None if token is None else token_hash(token),
                created_by=None,
                created_at=now,
                expires_at=now + INVITE_TTL,
                mail_status=InviteMailStatus.NOT_SENT,
            )
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_invite_one_pending_owner":
            assert org.slug is not None, "a live organization"
            raise OwnerInvitePending(org.slug) from exc
        raise
    if token is None:
        queue_mail(invite)
    return NewInvite(invite, token)


def queue_mail(invite: Invite) -> int:
    """In the caller's transaction, under the organization's lock: the invite's next
    mail round, with no token until its task makes one, so an earlier token stops
    working at once. The task is queued from inside the organization once the
    transaction commits. Its round."""
    assert connection.in_atomic_block, "queued with the change that asks for it"
    Invite.objects.filter(pk=invite.pk).update(
        token_hash=None,
        mail_round=F("mail_round") + 1,
        mail_status=InviteMailStatus.QUEUED,
    )
    invite.refresh_from_db(fields=["token_hash", "mail_round", "mail_status"])
    mail_round = invite.mail_round
    # Not at the top: orgs.tasks imports invite_mail, which imports this module.
    from .tasks import send_invite_mail

    with in_schema(invite.organization.schema_name):
        on_commit(lambda: send_invite_mail.delay(invite.pk, mail_round))
    return mail_round


HOUR_S = 3600
counts_clock: Callable[[], float] = time.time


def resend_invite(
    caller: Membership,
    pk: int,
    *,
    recent_password: bool,
    factor: policy.SecondFactor,
    now: datetime | None = None,
) -> Invite:
    """A new mail round for a pending invite of the caller's organization: its old
    token stops working, and it works 7 days from now. Whoever may make an invite of
    its role may resend it, a few times an hour (docs/adr/0050)."""
    now = now or timezone.now()
    # The checks run once here, so a refused caller spends no count, then again
    # under the lock after it.
    _, invite = _resendable(caller, pk, recent_password, factor, now)
    org = invite.organization
    with ratelimit.fail_closed():
        decision = ratelimit.fixed_window(
            f"invite-resend:{invite.pk}",
            limits_of(org).invite_resends_per_hour,
            counts_clock(),
            window_s=HOUR_S,
        )
    if not decision.allowed:
        raise TooManyAttemptsError(
            decision.retry_after, limit="invite_resends_per_hour"
        )
    with transaction.atomic():
        org = members.lock_organization(caller.organization_id)
        actor, invite = _resendable(
            caller, pk, recent_password, factor, now, locked=True
        )
        before = invite.expires_at
        invite.expires_at = now + INVITE_TTL
        Invite.objects.filter(pk=invite.pk).update(expires_at=invite.expires_at)
        queue_mail(invite)
        with in_schema(org.schema_name):
            audit.record(
                policy.Actor.of(actor, factor),
                Audited.INVITE_RESENT,
                Target.invite(invite),
                before={"expires_at": before},
                after={"expires_at": invite.expires_at},
                subject=invite.email,
            )
    members.log_change(
        "invite_resent",
        actor.user_id,
        f"invite {invite.pk} round {invite.mail_round}",
        org,
    )
    return invite


def _resendable(
    caller: Membership,
    pk: int,
    recent_password: bool,
    factor: policy.SecondFactor,
    now: datetime,
    *,
    locked: bool = False,
) -> tuple[Membership, Invite]:
    """The caller read again and the invite, or the refusal, in the route's order."""
    actor = members.role_again(caller, Action.INVITE_MEMBER, factor)
    pending = Invite.objects.pending(now).select_related("organization", "created_by")
    if locked:
        pending = pending.select_for_update(of=("self",))
    invite = pending.filter(
        pk=pk, organization_id=caller.organization_id, role__in=INVITE_ROLES
    ).first()
    if invite is None:
        raise InviteNotFound(pk)
    role = Membership.Role(invite.role)
    policy.require(policy.Actor.of(actor, factor), INVITE_ACTION[role])
    if role == Membership.Role.ADMIN and not recent_password:
        raise ReauthRequired
    if not mail_on():
        raise InvitesNotMailed
    return actor, invite


def pending_invites(org: Organization, now: datetime | None = None) -> QuerySet[Invite]:
    """The organization's invites that still work, newest first, with their makers.
    Never an owner invitation: the operator's, not the members'."""
    return (
        Invite.objects.pending(now or timezone.now())
        .select_related("created_by")
        .filter(organization=org, role__in=INVITE_ROLES)
        .order_by("-created_at", "-pk")
    )


def revoke_invite(
    caller: Membership,
    pk: int,
    now: datetime | None = None,
    *,
    factor: policy.SecondFactor,
) -> None:
    """Stop a pending invite of the caller's organization from working: whoever may
    make an invite of its role may revoke it."""
    now = now or timezone.now()
    with transaction.atomic():
        org = members.lock_organization(caller.organization_id)
        actor = members.role_again(caller, Action.INVITE_MEMBER, factor)
        invite = (
            Invite.objects.pending(now)
            .select_for_update()
            .filter(pk=pk, organization=org, role__in=INVITE_ROLES)
            .first()
        )
        if invite is None:
            raise InviteNotFound(pk)
        acting = policy.Actor.of(actor, factor)
        policy.require(acting, INVITE_ACTION[Membership.Role(invite.role)])
        Invite.objects.filter(pk=invite.pk).update(revoked_at=now)
        with in_schema(org.schema_name):
            members.record_revoked(acting, invite.pk, invite.email, now)
    members.log_change(
        "invite_revoked", actor.user_id, f"invite {invite.pk} as {invite.role}", org
    )


def claim(token: str, email: str, field: str, now: datetime) -> Invite:
    """The pending invite of this token for this email, locked with its organization
    until the transaction ends, so a token works once. Anything else is the same
    InvalidInvite on `field`."""
    assert connection.in_atomic_block, "the locks last one transaction"
    digest = token_hash(token)
    org_id = (
        Invite.objects.filter(token_hash=digest)
        .values_list("organization_id", flat=True)
        .first()
    )
    if org_id is None:
        raise InvalidInvite(field)
    # None: the operator dropped the unclaimed organization while this waited.
    org = members.lock_organization_if_any(org_id)
    if org is None or org.deleted_at is not None:
        raise InvalidInvite(field)
    # Read again after the lock: a use or a revocation committed meanwhile wins.
    invite = (
        Invite.objects.pending(now)
        # A closed account's too, before its deactivation has revoked them.
        .exclude(created_by__is_active=False)
        .select_for_update(of=("self",))
        .filter(token_hash=digest, organization=org)
        .first()
    )
    if invite is None or invite.email != User.objects.normalize_email(email):
        raise InvalidInvite(field)
    invite.organization = org
    return invite


def join(invite: Invite, user: User, now: datetime) -> Membership:
    """The user becomes a member with the invite's role, in no team, and the invite
    is used. An active member already: AlreadyAMember, and the invite stays
    pending."""
    org = invite.organization
    if members.members_of(org).filter(user=user).exists():
        raise AlreadyAMember
    membership = members.add_member(
        org, user, Membership.Role(invite.role), invited_by_id=invite.created_by_id
    )
    Invite.objects.filter(pk=invite.pk).update(used_at=now)
    with in_schema(org.schema_name):
        audit.record(
            # Only recorded: the audit keeps no factor, and nothing is decided with it.
            policy.Actor.of(membership, policy.SecondFactor.NOT_PROVEN),
            Audited.MEMBER_JOINED,
            Target.member(membership),
            after={"role": membership.role, "invite_id": invite.pk},
            subject=user.email,
        )
    return membership


def accept_invite(user: User, token: str, now: datetime | None = None) -> Membership:
    """An existing account joins the invite's organization. Its other organizations
    are untouched."""
    now = now or timezone.now()
    with transaction.atomic():
        invite = claim(token, user.email, "token", now)
        if not members.hold_active_account(user.pk):
            raise InvalidInvite("token")
        membership = join(invite, user, now)
    log_joined(invite, membership)
    return membership


def log_joined(invite: Invite, membership: Membership) -> None:
    members.log_change(
        "invite_accepted",
        membership.user_id,
        f"invite {invite.pk}, membership {membership.pk} as {membership.role}",
        invite.organization,
    )
