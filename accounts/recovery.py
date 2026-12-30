"""Recovery proofs: the operator issues one to a person kept out of /login by wrong
passwords on their email; with it and their password, one login skips the per-email
count. Why, and how attempts are bounded: docs/adr/0016-rate-limiting.md, amended for
operator-issued recovery."""

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from django.db import connection, transaction
from django.utils import timezone

from core.db import delete_in_parts
from orgs import operator_log
from orgs.operator_log import OperatorAction

from .errors import NoAccountToRecover
from .models import (
    RECOVERY_PROOF_ATTEMPTS,
    RECOVERY_PROOF_KEPT,
    RECOVERY_PROOF_LIFETIME,
    AccountEvent,
    RecoveryProof,
    User,
)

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
        user = lock_account(email)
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
        operator_log.record(
            operator,
            OperatorAction.RECOVERY_ISSUED,
            organization=None,
            changes={
                "user_id": user.pk,
                "proof_id": row.pk,
                "expires_at": row.expires_at,
            },
            ran_by=ran_by,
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
        user = lock_account(email)
        ended = _end_live(user.pk, now)
        if ended:
            operator_log.record(
                operator,
                OperatorAction.RECOVERY_ENDED,
                organization=None,
                changes={"user_id": user.pk, "proofs_ended": ended},
                ran_by=ran_by,
            )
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


@dataclass(frozen=True)
class Claim:
    proof_id: int
    user_id: int


class ProofGone(Exception):
    """The claimed proof was used or ended between the claim and the spend."""


# Takes one of the proof's attempts before the password is checked, committed on its
# own, so that however many requests send the proof at once, at most
# RECOVERY_PROOF_ATTEMPTS passwords are checked with it. The conditions on
# recovery_proofs are on the row being updated: Postgres checks them again on its
# newest version after waiting for another claim's lock.
_CLAIM_ATTEMPT = """
UPDATE recovery_proofs AS p SET attempts = p.attempts + 1
FROM users AS u
WHERE p.proof_hash = %(hash)s AND u.id = p.user_id AND u.email = %(email)s
  AND p.used_at IS NULL AND p.ended_at IS NULL
  AND p.expires_at > %(now)s AND p.attempts < %(attempts)s
RETURNING p.id, p.user_id
"""


def claim_attempt(proof: str, email: str, now: datetime) -> Claim | None:
    """None for a proof that is not a live one of this email's: the login is then an
    ordinary one. Never inside a transaction of the caller's."""
    with connection.cursor() as cursor:
        cursor.execute(
            _CLAIM_ATTEMPT,
            {
                "hash": _hash(proof),
                "email": email,
                "now": now,
                "attempts": RECOVERY_PROOF_ATTEMPTS,
            },
        )
        claimed = cursor.fetchone()
    return Claim(*claimed) if claimed is not None else None


def spend(claim: Claim, user_id: int, now: datetime) -> None:
    """Inside the session's transaction, after the person's lock. A proof is spent
    only on a login of the person it was claimed for."""
    spent = RecoveryProof.objects.filter(
        pk=claim.proof_id,
        user_id=user_id,
        used_at__isnull=True,
        ended_at__isnull=True,
    ).update(used_at=now)
    if not spent:
        raise ProofGone


def log_used(claim: Claim, session_id: uuid.UUID) -> None:
    log.info(
        "recovery proof used",
        extra={
            "user_id": claim.user_id,
            "proof_id": claim.proof_id,
            "session_id": str(session_id),
        },
    )


def lock_account(email: str) -> User:
    """The account an operator's command acts on, by its email as typed, its row
    locked as start_session locks it: before its proofs, factor and sessions."""
    user = (
        User.objects.select_for_update(no_key=True)
        .filter(email=User.objects.normalize_email(email))
        .first()
    )
    if user is None or not user.is_active or not user.has_usable_password():
        raise NoAccountToRecover
    return user


def _end_live(user_id: int, now: datetime) -> int:
    return RecoveryProof.objects.filter(
        user_id=user_id, used_at__isnull=True, ended_at__isnull=True
    ).update(ended_at=now)


def _hash(proof: str) -> str:
    return hashlib.sha256(proof.encode()).hexdigest()


def delete_old(now: datetime | None = None) -> int:
    """Proofs whose end passed RECOVERY_PROOF_KEPT ago: every proof is used or ended
    by its expiry, or expires."""
    now = now or timezone.now()
    deleted = delete_in_parts(
        RecoveryProof.objects.filter(expires_at__lt=now - RECOVERY_PROOF_KEPT)
    )
    log.info("deleted %d recovery proofs", deleted)
    return deleted
