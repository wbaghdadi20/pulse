"""Password reset by email: a person asks with their email, a link reaches the
account's address, and the link sets a new password once and ends every session.
Why the token is made by the mail task and never queued: docs/adr/0050."""

import hashlib
import logging
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils.crypto import salted_hmac

from core import ratelimit
from core.db import database_clock, delete_at_once
from core.mail import (
    MAIL_TIMEOUT_S,
    MailOff,
    MailRateLimited,
    MailRefused,
    MailUnavailable,
    link,
    mail_on,
    retry_delay,
    send,
)
from core.models import MailKind
from orgs import tenancy

from .errors import InvalidResetToken, PasswordResetOff, WeakPassword
from .models import AccountEvent, PasswordReset, User
from .services import _lock_person, record_event

RESET_MAIL_DELAYS_S = (30, 60, 120)
NOTICE_MAIL_DELAYS_S = (30, 60, 120, 240, 480, 900)
HOUR_S = 3600
EXPIRED_RESET_KEPT = timedelta(days=1)

log = logging.getLogger(__name__)
counts_clock: Callable[[], float] = time.time

RESET_SUBJECT = "[Pulse] Reset your password"
NOTICE_SUBJECT = "[Pulse] Your password was changed"


def require_on() -> None:
    if not mail_on():
        raise PasswordResetOff


def ask(email: str, address: str) -> None:
    """Queue a reset mail for the email's account. An email with no account queues
    one that does nothing: both make one indexed read and one message, so the
    answer and its time say nothing about accounts. The message carries the
    account's id, never the email, which a worker would log on receiving it. Over
    the address's count or the email's, nothing is queued."""
    require_on()
    email = User.objects.normalize_email(email)
    now = counts_clock()
    with ratelimit.fail_closed():
        allowed = (
            ratelimit.fixed_window(
                f"reset-address:{address}",
                settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE,
                now,
            ).allowed
            # Not counted past the address's limit: one client's flood does not
            # spend the person's own requests.
            and ratelimit.fixed_window(
                _email_key(email),
                settings.PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR,
                now,
                window_s=HOUR_S,
            ).allowed
        )
    if not allowed:
        log.info("password reset not queued: over a limit")
        return
    user_id = User.objects.filter(email=email).values_list("pk", flat=True).first()
    # Not at the top: accounts.tasks imports this module.
    from .tasks import send_password_reset

    send_password_reset.delay(user_id)


def _email_key(email: str) -> str:
    digest = salted_hmac(
        "accounts.password-reset", email, algorithm="sha256"
    ).hexdigest()
    return f"reset-email:{digest}"


@dataclass(frozen=True)
class Minted:
    email: str
    token: str = field(repr=False)


def send_link(user_id: int | None, attempt: int = 0) -> float | None:
    """One attempt at the reset mail: a new token replaces the account's live one,
    then the mail goes. Seconds until the next attempt, or None when there is none
    to make."""
    if user_id is None or not mail_on():
        if user_id is None:
            log.info("password reset asked for no account")
        return None
    minted = _mint(user_id)
    if minted is None:
        log.info("password reset asked for no account", extra={"user_id": user_id})
        return None
    body = (
        "Someone asked to reset the password of your Pulse account.\n\n"
        f"Reset it: {link('/password-reset', minted.token)}\n\n"
        f"It works once, for {settings.PULSE_PASSWORD_RESET_LINK_MINUTES} minutes. "
        "Only the newest link works.\n"
        "If you did not ask, ignore this message: your password stays as it is.\n\n"
        f"Through the API: POST {settings.PULSE_PUBLIC_URL.rstrip('/')}"
        '/password-reset/confirm with "token" (the part of the link after '
        '"token=") and your new "password".\n'
    )
    wait = _attempt(minted.email, RESET_SUBJECT, body, MailKind.PASSWORD_RESET, attempt)
    if wait == 0:
        log.info("password reset mailed", extra={"user_id": user_id})
        return None
    if wait is None:
        PasswordReset.objects.filter(
            user_id=user_id, token_hash=token_hash(minted.token)
        ).delete()
        log.warning("password reset not mailed", extra={"user_id": user_id})
    return wait


def _mint(user_id: int) -> Minted | None:
    """Under the person's lock, as a login: two requests' tokens replace each other
    in turn. An account gone, or one nobody can log in to, gets none."""
    now = database_clock()
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        user = User.objects.select_for_update(no_key=True).filter(pk=user_id).first()
        if user is None or not user.has_usable_password():
            return None
        PasswordReset.objects.update_or_create(
            user=user,
            defaults={
                "token_hash": token_hash(token),
                "created_at": now,
                "expires_at": now
                + timedelta(minutes=settings.PULSE_PASSWORD_RESET_LINK_MINUTES),
            },
        )
    return Minted(user.email, token)


def _attempt(
    to: str, subject: str, body: str, kind: MailKind, attempt: int
) -> float | None:
    """0 when the relay took it; seconds until a retry; None when no retry is left
    (or the relay refused the address for good, or mail is off)."""
    delays: Sequence[float] = (
        RESET_MAIL_DELAYS_S if kind == MailKind.PASSWORD_RESET else NOTICE_MAIL_DELAYS_S
    )
    try:
        send(to, subject, body, kind=kind, organization=None, timeout=MAIL_TIMEOUT_S)
    except MailOff:
        return None
    except MailRefused as exc:
        return None if exc.permanent else retry_delay(attempt, delays)
    except MailRateLimited as exc:
        return retry_delay(attempt, delays, exc.retry_after)
    except MailUnavailable, SoftTimeLimitExceeded:
        return retry_delay(attempt, delays)
    return 0


def confirm(token: str, password: str, address: str | None = None) -> None:
    """A new password with a link: InvalidResetToken for any token that is not a live
    one, WeakPassword when sign-up's rules refuse it (the link still works), then
    the reset."""
    holder = _holder_of(token)
    try:
        # AUTH_PASSWORD_VALIDATORS; the user lets it reject "password = my email".
        validate_password(password, user=User(email=holder.email))
    except ValidationError as exc:
        raise WeakPassword(exc.messages) from exc
    reset_password(token, password, address)


def _holder_of(token: str, now: datetime | None = None) -> User:
    now = now or database_clock()
    reset = (
        PasswordReset.objects.select_related("user")
        .filter(token_hash=token_hash(token), expires_at__gt=now)
        .first()
    )
    if reset is None:
        raise InvalidResetToken
    return reset.user


# Spends the link: of two requests with one token, the second deletes nothing.
_SPEND = """
DELETE FROM password_resets
WHERE token_hash = %(hash)s AND user_id = %(user_id)s AND expires_at > %(now)s
RETURNING id
"""


def reset_password(
    token: str, password: str, address: str | None = None, now: datetime | None = None
) -> None:
    """The new password, the link spent and every session of the account ended, all
    at once; then a notice to the account's address."""
    now = now or database_clock()
    digest = token_hash(token)
    with transaction.atomic():
        user_id = (
            PasswordReset.objects.filter(token_hash=digest)
            .values_list("user_id", flat=True)
            .first()
        )
        if user_id is None:
            raise InvalidResetToken
        _lock_person(user_id)
        with connection.cursor() as cursor:
            cursor.execute(_SPEND, {"hash": digest, "user_id": user_id, "now": now})
            if cursor.fetchone() is None:
                raise InvalidResetToken
        user = User.objects.get(pk=user_id)
        user.set_password(password)
        user.save(update_fields=["password"])
        ended = user.sessions.filter(revoked_at__isnull=True).update(revoked_at=now)
        record_event(user_id, AccountEvent.Action.PASSWORD_RESET, address, now)
        from .tasks import send_password_notice

        tenancy.on_commit(lambda: send_password_notice.delay(user_id))
    log.warning(
        "password reset: every session ended",
        extra={"user_id": user_id, "sessions_ended": ended},
    )


def send_notice(user_id: int, attempt: int = 0) -> float | None:
    """One attempt at the mail saying the password changed. Seconds until the next
    attempt, or None."""
    if not mail_on():
        return None
    changed = (
        AccountEvent.objects.filter(
            user_id=user_id, action=AccountEvent.Action.PASSWORD_RESET
        )
        .order_by("-at")
        .values_list("user__email", "at")
        .first()
    )
    if changed is None:
        log.info("password notice for an account gone", extra={"user_id": user_id})
        return None
    email, at = changed
    body = (
        f"The password of your Pulse account was changed at "
        f"{at:%Y-%m-%d %H:%M} UTC, and every session of the account was ended.\n\n"
        "If it was not you, contact whoever runs Pulse for you.\n"
    )
    wait = _attempt(email, NOTICE_SUBJECT, body, MailKind.ACCOUNT_NOTICE, attempt)
    if wait == 0:
        log.info("password notice mailed", extra={"user_id": user_id})
        return None
    if wait is None:
        log.warning("password notice not mailed", extra={"user_id": user_id})
    return wait


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def delete_expired(now: datetime | None = None) -> int:
    """Links that expired over a day ago, unused: a use deletes its own."""
    now = now or database_clock()
    deleted = delete_at_once(
        PasswordReset.objects.filter(expires_at__lt=now - EXPIRED_RESET_KEPT)
    )
    log.info("deleted %d expired password resets", deleted)
    return deleted
