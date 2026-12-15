"""Second factors: an authenticator app's TOTP codes and single-use recovery codes.
The only module that imports pyotp. No sessions or events here: the services that
prove a session or change a factor call these. Why each choice: docs/adr/0056-mfa.md
"""

import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol, cast

import pyotp  # noqa: TID251
from django.conf import settings
from django.db.models import F, Model, OuterRef, QuerySet, Subquery
from django.db.models.functions import Now
from redis.exceptions import RedisError

from core import encryption, ratelimit
from core.db import database_clock
from core.errors import TooManyAttemptsError, UnavailableError
from orgs.policy import SecondFactor

from .models import MfaFactor, MfaRecoveryCode

ISSUER = "Pulse"
STEP_S = 30
DIGITS = 6
DRIFT_STEPS = 1
RECOVERY_CODES = 10
RECOVERY_CODE_LENGTH = 10
# No 0/o, 1/l/i: read off a screen or paper and typed again.
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_WINDOW_S = 3600

log = logging.getLogger(__name__)
# The clock of the wrong-code counts' hour; tests pin it.
attempts_clock: Callable[[], float] = time.time


class Used(Enum):
    TOTP = "totp"
    RECOVERY_CODE = "recovery_code"


@dataclass(frozen=True)
class Enrolment:
    secret: str = field(repr=False)
    otpauth_uri: str = field(repr=False)


def state(confirmed_at: datetime | None, mfa_at: datetime | None) -> SecondFactor:
    """A session is proven when it proved the account's confirmed factor after that
    factor was confirmed: one confirmed later (a replacement, a reset and a new
    enrolment) is not proven by an older proof."""
    if confirmed_at is None:
        return SecondFactor.NOT_ENROLLED
    if mfa_at is not None and mfa_at >= confirmed_at:
        return SecondFactor.PROVEN
    return SecondFactor.NOT_PROVEN


def with_second_factor[M: Model](query: QuerySet[M], through: str = "") -> QuerySet[M]:
    """The query annotated with `session_mfa_at`, the joined session's `mfa_at`
    (`through` is the path to it), and `factor_confirmed_at`, the account's confirmed
    factor's: in the same statement, no query more."""
    confirmed = MfaFactor.objects.filter(
        user_id=OuterRef("user_id"), confirmed_at__isnull=False
    ).values("confirmed_at")[:1]
    annotated = query.annotate(
        session_mfa_at=F(f"{through}mfa_at"),
        factor_confirmed_at=Subquery(confirmed),
    )
    return cast("QuerySet[M]", annotated)


class _Annotated(Protocol):
    session_mfa_at: datetime | None
    factor_confirmed_at: datetime | None


def state_of(row: Model) -> SecondFactor:
    """state() of a row with_second_factor() annotated."""
    annotated = cast(_Annotated, row)
    return state(annotated.factor_confirmed_at, annotated.session_mfa_at)


def is_enrolled(user_id: int) -> bool:
    return confirmed_factor(user_id).exists()


def confirmed_factor_id(user_id: int) -> int | None:
    return confirmed_factor(user_id).values_list("pk", flat=True).first()


def confirmed_factor(user_id: int) -> QuerySet[MfaFactor]:
    return MfaFactor.objects.filter(user_id=user_id, confirmed_at__isnull=False)


def pending_factor(user_id: int) -> QuerySet[MfaFactor]:
    return MfaFactor.objects.filter(user_id=user_id, confirmed_at__isnull=True)


# ---- Enrolling --------------------------------------------------------------------


def new_pending_factor(user_id: int, email: str, now: datetime) -> Enrolment:
    """A new pending factor in place of any pending one. The caller holds the
    person's lock."""
    secret = pyotp.random_base32()
    sealed = encryption.seal(secret.encode())
    pending_factor(user_id).delete()
    MfaFactor.objects.create(
        user_id=user_id,
        secret_ciphertext=sealed.token,
        key_id=sealed.key_id,
        created_at=now,
    )
    uri = _totp(secret).provisioning_uri(name=email, issuer_name=ISSUER)
    return Enrolment(secret, uri)


def confirm_pending(factor: MfaFactor, code: str) -> bool:
    """The pending factor confirmed by a code from its app, replacing any confirmed
    one: False for a wrong code. The caller holds the person's lock."""
    if not _accept_totp(factor, code):
        return False
    confirmed_factor(factor.user_id).delete()
    MfaFactor.objects.filter(pk=factor.pk).update(confirmed_at=Now())
    return True


def new_recovery_codes(user_id: int, now: datetime) -> list[str]:
    """Ten new codes in place of every old one: shown once, kept as SHA-256."""
    codes = [_new_recovery_code() for _ in range(RECOVERY_CODES)]
    MfaRecoveryCode.objects.filter(user_id=user_id).delete()
    MfaRecoveryCode.objects.bulk_create(
        MfaRecoveryCode(user_id=user_id, code_hash=_code_hash(code), created_at=now)
        for code in codes
    )
    return [_shown(code) for code in codes]


def forget(user_id: int) -> None:
    """Every factor and recovery code of the account deleted."""
    MfaFactor.objects.filter(user_id=user_id).delete()
    MfaRecoveryCode.objects.filter(user_id=user_id).delete()


# ---- Checking a code --------------------------------------------------------------


def normalized(code: str) -> str:
    """Spaces and dashes dropped, lower case: how a code is compared."""
    return re.sub(r"[\s-]", "", code).lower()


def is_totp_shaped(code: str) -> bool:
    return len(code) == DIGITS and code.isascii() and code.isdigit()


def is_recovery_shaped(code: str) -> bool:
    return len(code) == RECOVERY_CODE_LENGTH and set(code) <= set(RECOVERY_ALPHABET)


def spend(user_id: int, code: str) -> Used | None:
    """The account's confirmed factor accepts `code` (normalized): a TOTP code of a
    step after the last one accepted, or an unused recovery code, which is then
    used. None when it does not. Inside the caller's transaction, so what it spends
    is spent only with the rest of the change."""
    if is_totp_shaped(code):
        factor = confirmed_factor(user_id).first()
        return Used.TOTP if factor is not None and _accept_totp(factor, code) else None
    spent = MfaRecoveryCode.objects.filter(
        user_id=user_id, code_hash=_code_hash(code), used_at__isnull=True
    ).update(used_at=Now())
    return Used.RECOVERY_CODE if spent else None


@dataclass(frozen=True)
class Attempt:
    key: str
    at: float


def count_attempt(user_id: int) -> Attempt:
    """One code checked for the account this hour, by any route: 429 over
    PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR, 503 when it cannot be counted."""
    attempt = Attempt(f"mfa-code:{user_id}", attempts_clock())
    with ratelimit.fail_closed():
        decision = ratelimit.fixed_window(
            attempt.key,
            settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR,
            attempt.at,
            window_s=CODE_WINDOW_S,
        )
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after)
    return attempt


def not_a_failure(attempt: Attempt) -> None:
    """A right code's count given back, after its change committed. Redis failing
    here costs the person one count of the hour, never the change."""
    try:
        ratelimit.give_back(attempt.key, attempt.at, window_s=CODE_WINDOW_S)
    except RedisError:
        log.warning("a right code's count not given back")


def _accept_totp(factor: MfaFactor, code: str) -> bool:
    if not is_totp_shaped(code):
        return False
    totp = _totp(_secret_of(factor))
    now_step = int(database_clock().timestamp()) // STEP_S
    for step in range(now_step - DRIFT_STEPS, now_step + DRIFT_STEPS + 1):
        if not pyotp.utils.strings_equal(totp.generate_otp(step), code):
            continue
        # Of two requests with one code, one changes the row: the other is a replay.
        if MfaFactor.objects.filter(pk=factor.pk, last_step__lt=step).update(
            last_step=step
        ):
            return True
    return False


def _secret_of(factor: MfaFactor) -> str:
    try:
        return encryption.unseal(bytes(factor.secret_ciphertext)).decode()
    except encryption.CannotDecrypt:
        log.error("mfa secret unreadable", extra={"user_id": factor.user_id})
        raise UnavailableError(
            "The second factor cannot be checked right now.", 60
        ) from None


def _totp(secret: str) -> pyotp.TOTP:
    return pyotp.TOTP(secret, digits=DIGITS, interval=STEP_S)


def _new_recovery_code() -> str:
    return "".join(
        secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_CODE_LENGTH)
    )


def _shown(code: str) -> str:
    half = RECOVERY_CODE_LENGTH // 2
    return f"{code[:half]}-{code[half:]}"


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()
