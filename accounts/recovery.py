"""Recovery proofs: the operator issues one to a person kept out of /login by wrong
passwords on their email; with it and their password, one login skips the per-email
count. Why, and how attempts are bounded: docs/adr/0016-rate-limiting.md, amended for
operator-issued recovery."""

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from .errors import NoAccountToRecover
from .models import RECOVERY_PROOF_LIFETIME, AccountEvent, RecoveryProof, User

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class IssuedProof:
    proof: str = field(repr=False)
    expires_at: datetime
    proof_id: int


def issue(
    email: str, operator: str, ran_by: str, now: datetime | None = None
) -> IssuedProof:
    """A new proof for the account, which ends the one still live."""
    now = now or timezone.now()
    proof = secrets.token_urlsafe(32)
    with transaction.atomic():
        user = _lock_account(email)
        _end_live(user.pk, now)
        row = RecoveryProof.objects.create(
            user=user,
            proof_hash=_hash(proof),
            issued_by=operator,
            ran_by=ran_by,
            created_at=now,
            expires_at=now + RECOVERY_PROOF_LIFETIME,
        )
        AccountEvent.objects.create(
            user=user, action=AccountEvent.Action.RECOVERY_ISSUED, at=now
        )
    log.warning(
        "recovery proof issued",
        extra={
            "operator": operator,
            "ran_by": ran_by,
            "user_id": user.pk,
            "proof_id": row.pk,
            "expires_at": row.expires_at.isoformat(),
        },
    )
    return IssuedProof(proof, row.expires_at, row.pk)


def end(email: str, operator: str, ran_by: str, now: datetime | None = None) -> int:
    """Ends the account's live proof, if it has one."""
    now = now or timezone.now()
    with transaction.atomic():
        user = _lock_account(email)
        ended = _end_live(user.pk, now)
    log.warning(
        "recovery proof ended",
        extra={
            "operator": operator,
            "ran_by": ran_by,
            "user_id": user.pk,
            "ended": ended,
        },
    )
    return ended


def _lock_account(email: str) -> User:
    """The person's row, locked as start_session locks it: before their proofs."""
    user = (
        User.objects.select_for_update(no_key=True)
        .filter(email=User.objects.normalize_email(email))
        .first()
    )
    if user is None or not user.has_usable_password():
        raise NoAccountToRecover
    return user


def _end_live(user_id: int, now: datetime) -> int:
    return RecoveryProof.objects.filter(
        user_id=user_id, used_at__isnull=True, ended_at__isnull=True
    ).update(ended_at=now)


def _hash(proof: str) -> str:
    return hashlib.sha256(proof.encode()).hexdigest()
