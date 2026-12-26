"""Password reset by email: a person asks with their email, a link reaches the
account's address, and the link sets a new password once and ends every session.
Why the token is made by the mail task and never queued: docs/adr/0050."""

import hashlib
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils.crypto import salted_hmac
from kombu.exceptions import OperationalError

from core import ratelimit
from core.db import database_clock, delete_at_once
from core.errors import UnavailableError
from core.mail import link, mail_on
from core.models import MailKind
from orgs import tenancy

from . import mailing, passwords
from .errors import InvalidResetToken, PasswordResetOff, WeakPassword
from .mailing import NOTICE_MAIL_DELAYS_S
from .models import AccountEvent, PasswordReset, User
from .services import lock_person, record_event

RESET_MAIL_DELAYS_S = (30, 60, 120)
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
    account's id, never the email, which a worker would log on receiving it, and
    the time, by which its copies are told from a newer request. Over the address's
    count or the email's, nothing is queued."""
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

    try:
        send_password_reset.delay(user_id, database_clock())
    except OperationalError as exc:
        raise UnavailableError(
            "The mail cannot be queued right now; try again shortly.", 5
        ) from exc


def _email_key(email: str) -> str:
    digest = salted_hmac(
        "accounts.password-reset", email, algorithm="sha256"
    ).hexdigest()
    return f"reset-email:{digest}"


@dataclass(frozen=True)
class Minted:
    email: str
    token: str = field(repr=False)
    at: datetime


@dataclass(frozen=True)
class Retry:
    """The next attempt: how long to wait, and its `since`."""

    wait_s: float
    since: datetime


def send_link(
    user_id: int | None, since: datetime | None, attempt: int = 0
) -> Retry | None:
    """One attempt at the reset mail: a new token replaces the account's live one,
    then the mail goes. `since`, on the database's clock, is when the link was asked
    for or, for a retry, when the failed attempt made its own: nothing is done when a
    link was made or a password reset after it, as for a copy of a message already
    run. A `since` of None, from a release whose message lacks it, checks nothing.
    None when there is no next attempt to make."""
    if user_id is None:
        log.info("password reset asked for no account")
        return None
    if not mail_on():
        return None
    minted = _mint(user_id, since)
    if minted is None:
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
    wait = mailing.attempt(
        minted.email,
        RESET_SUBJECT,
        body,
        MailKind.PASSWORD_RESET,
        attempt,
        RESET_MAIL_DELAYS_S,
    )
    if wait == 0:
        log.info("password reset mailed", extra={"user_id": user_id})
        return None
    if wait is None:
        PasswordReset.objects.filter(
            user_id=user_id, token_hash=token_hash(minted.token)
        ).update(expires_at=database_clock())
        log.warning("password reset not mailed", extra={"user_id": user_id})
        return None
    return Retry(wait, minted.at)


def _mint(user_id: int, since: datetime | None) -> Minted | None:
    """Under the person's lock, as a login: two requests' tokens replace each other
    in turn, and two copies of one message find each other's. An account gone, or one
    nobody can log in to, gets none."""
    lines = {"user_id": user_id}
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        user = User.objects.select_for_update(no_key=True).filter(pk=user_id).first()
        if user is None or not user.is_active or not user.has_usable_password():
            log.info(
                "password reset not sent: the account is gone or cannot log in",
                extra=lines,
            )
            return None
        now = database_clock()
        if since is not None and since < now - EXPIRED_RESET_KEPT:
            log.info("password reset not sent: asked over a day ago", extra=lines)
            return None
        if since is not None and _overtaken(user, since):
            log.info("password reset not sent: a newer link or reset", extra=lines)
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
    return Minted(user.email, token, now)


def _overtaken(user: User, since: datetime) -> bool:
    """A link made since then, or one used: a used link leaves no row, its account
    event stays. A link never used, or whose mail failed, keeps its row a day after
    its end (`delete_expired`)."""
    return (
        PasswordReset.objects.filter(user=user, created_at__gt=since).exists()
        or AccountEvent.objects.filter(
            user=user, action=AccountEvent.Action.PASSWORD_RESET, at__gt=since
        ).exists()
    )


def confirm(token: str, password: str, address: str | None = None) -> None:
    """A new password with a link: InvalidResetToken for any token that is not a live
    one, WeakPassword when sign-up's rules refuse it (the link still works), then
    the reset."""
    holder = _holder_of(token)
    if refused := passwords.refusals(password, holder.email):
        raise WeakPassword(refused)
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
        lock_person(user_id)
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
    wait = mailing.attempt(
        email,
        NOTICE_SUBJECT,
        body,
        MailKind.ACCOUNT_NOTICE,
        attempt,
        NOTICE_MAIL_DELAYS_S,
    )
    if wait == 0:
        log.info("password notice mailed", extra={"user_id": user_id})
        return None
    if wait is None:
        log.warning("password notice not mailed", extra={"user_id": user_id})
    return wait


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def delete_expired(now: datetime | None = None) -> int:
    """Links that ended over a day ago, unused: a use deletes its own. Until then the
    row tells a copy of its message that it ran; after that the copy is too old."""
    now = now or database_clock()
    deleted = delete_at_once(
        PasswordReset.objects.filter(expires_at__lt=now - EXPIRED_RESET_KEPT)
    )
    log.info("deleted %d expired password resets", deleted)
    return deleted
