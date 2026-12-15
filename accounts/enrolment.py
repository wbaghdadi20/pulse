"""A person setting up, removing and renewing their own second factor. Each change
runs under the person's row lock, the login's, and takes no other lock
(docs/adr/0056-mfa.md)."""

import logging
import uuid
from datetime import datetime

from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone

from orgs import operator_log
from orgs.members import roles_held_by
from orgs.operator_log import OperatorAction
from orgs.policy import role_needs_second_factor

from . import mfa, mfa_notices, recovery
from .authentication import Access
from .errors import (
    MfaRequiredForRole,
    NoSecondFactor,
    ReauthRequired,
    SessionEnded,
    WrongConfirmationCode,
)
from .models import AccountEvent, Session, User, session_is_open
from .services import lock_person, record_event, require_recent_password_under_lock

log = logging.getLogger(__name__)


def start(user: User, now: datetime | None = None) -> mfa.Enrolment:
    """A new secret waiting for its first code, in place of any waiting one. A
    confirmed factor stays and works until the new one is confirmed."""
    now = now or timezone.now()
    with transaction.atomic():
        lock_person(user.pk)
        return mfa.new_pending_factor(user.pk, user.email, now)


def confirm(
    user: User,
    access: Access,
    code: str,
    address: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """The waiting factor confirmed by a code from its app, in place of any confirmed
    one: ten recovery codes in place of any old ones, and this session proven. A
    replacement needs a recent password and code of the factor it replaces, as
    starting it did. A wrong code is counted and recorded, and confirms nothing."""
    now = now or timezone.now()
    # Counted only where there is a code to check: a token alone must not spend
    # the account's count.
    if not mfa.pending_factor(user.pk).exists():
        raise NoSecondFactor
    attempt = mfa.count_attempt(user.pk)
    codes: list[str] | None = None
    try:
        with transaction.atomic():
            lock_person(user.pk)
            pending = mfa.pending_factor(user.pk).first()
            if pending is None:
                raise NoSecondFactor
            replacing = mfa.is_enrolled(user.pk)
            if replacing:
                require_recent_password_under_lock(access, now)
            done = (
                AccountEvent.Action.MFA_REPLACED
                if replacing
                else AccountEvent.Action.MFA_ENROLLED
            )
            if mfa.confirm_pending(pending, code):
                codes = mfa.new_recovery_codes(user.pk, now)
                _prove(user.pk, access.claims.session_id, now)
                mfa_notices.queue(record_event(user.pk, done, address, now))
    except NoSecondFactor, ReauthRequired:
        mfa.not_a_failure(attempt)
        raise
    if codes is None:
        record_event(user.pk, AccountEvent.Action.MFA_CODE_FAILED, address, now)
        raise WrongConfirmationCode
    mfa.not_a_failure(attempt)
    return codes


def remove(
    user: User,
    access: Access,
    address: str | None = None,
    now: datetime | None = None,
) -> None:
    """The account's factor and recovery codes deleted, and every other session of
    the account ended: a session that proved the factor is no longer trusted. Not
    while the person holds a role that needs one, in any organization."""
    now = now or timezone.now()
    with transaction.atomic():
        lock_person(user.pk)
        if not mfa.is_enrolled(user.pk):
            raise NoSecondFactor
        require_recent_password_under_lock(access, now)
        # Read without locking the memberships: a promotion committing meanwhile
        # leaves an admin without a factor, whom the policy then refuses.
        if any(role_needs_second_factor(role) for role in roles_held_by(user)):
            raise MfaRequiredForRole
        mfa.forget(user.pk)
        open_sessions = Session.objects.filter(
            user_id=user.pk, revoked_at__isnull=True, expires_at__gt=now
        )
        session_id = access.claims.session_id
        open_sessions.exclude(pk=session_id).update(revoked_at=now)
        open_sessions.filter(pk=session_id).update(mfa_at=None)
        mfa_notices.queue(
            record_event(user.pk, AccountEvent.Action.MFA_REMOVED, address, now)
        )


def reset_by_operator(
    email: str, operator: str, ran_by: str, now: datetime | None = None
) -> tuple[str, int]:
    """The operator's reset, once acksession has checked it is the person: their
    factor and recovery codes deleted and every open session ended, so their next
    change as an owner or admin asks for a new factor. The account's email and the
    sessions ended."""
    now = now or timezone.now()
    with transaction.atomic():
        user = recovery.lock_account(email)
        if not mfa.is_enrolled(user.pk):
            raise NoSecondFactor
        mfa.forget(user.pk)
        ended = Session.objects.filter(
            user_id=user.pk, revoked_at__isnull=True, expires_at__gt=now
        ).update(revoked_at=now)
        mfa_notices.queue(
            record_event(user.pk, AccountEvent.Action.MFA_RESET_BY_OPERATOR, None, now)
        )
        operator_log.record(
            operator,
            OperatorAction.MFA_RESET,
            organization=None,
            changes={"user_id": user.pk, "sessions_ended": ended},
            ran_by=ran_by,
        )
    log.warning(
        "second factor reset",
        extra={
            "operator": operator,
            "ran_by": ran_by,
            "user_id": user.pk,
            "sessions_ended": ended,
        },
    )
    return user.email, ended


def replace_recovery_codes(
    user: User,
    access: Access,
    address: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Ten new recovery codes; the old ones stop working."""
    now = now or timezone.now()
    with transaction.atomic():
        lock_person(user.pk)
        if not mfa.is_enrolled(user.pk):
            raise NoSecondFactor
        require_recent_password_under_lock(access, now)
        codes = mfa.new_recovery_codes(user.pk, now)
        record_event(
            user.pk, AccountEvent.Action.MFA_RECOVERY_CODES_REPLACED, address, now
        )
    return codes


def _prove(user_id: int, session_id: uuid.UUID, now: datetime) -> None:
    # On the database's clock, as the factor's confirmed_at: the comparison of the
    # two decides whether the session is proven.
    touched = Session.objects.filter(
        session_is_open(session_id, now), user_id=user_id
    ).update(mfa_at=Now())
    if not touched:
        raise SessionEnded
