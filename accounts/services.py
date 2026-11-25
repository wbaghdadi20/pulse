"""Accounts and their sessions. Why sessions rotate their refresh tokens and end a
session on reuse, and what counts as a recent password: docs/adr/0030-sessions.md."""

import ipaddress
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import IntegrityError, connection, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.crypto import salted_hmac

from core import logs, ratelimit
from core.db import violated_constraint
from core.errors import TooManyAttemptsError
from orgs import members
from orgs import services as orgs
from orgs.models import Membership

from . import tokens
from .errors import (
    EmailTaken,
    InvalidCredentials,
    InvalidPassword,
    InvalidRefreshToken,
    NoSuchSession,
    SessionEnded,
)
from .models import (
    LABEL_MAX_LENGTH,
    AccountEvent,
    RefreshToken,
    Session,
    User,
    session_is_open,
)

# A login lasts this long, however much it is used.
SESSION_LIFETIME = timedelta(days=30)
# A refresh token's longest life; its session's end comes first when sooner.
REFRESH_TOKEN_LIFETIME = timedelta(days=30)
# Open sessions a person may have; a login beyond it ends the one unused longest.
MAX_SESSIONS = 10
# How long an ended session is kept before the daily task deletes it.
ENDED_SESSION_KEPT = timedelta(days=30)
# A password typed this long ago, at a login or /reauth, still allows a sensitive action.
RECENT_PASSWORD = timedelta(minutes=5)

log = logging.getLogger(__name__)
# The clock of the per-email limit's minute; tests pin it.
attempts_clock: Callable[[], float] = time.time


def signup(email: str, password: str, organization_name: str, slug: str) -> Membership:
    """The account, its organization with the organization's schema, and the
    account's owner membership there: all of it, or none of it."""
    orgs.check_slug(slug)
    try:
        # Bounded from the first statement: the user's INSERT can wait on another
        # signup's uncommitted row with the same email.
        with transaction.atomic(), orgs.bounded_lock_waits():
            user = User.objects.create_user(email, password)
            org = orgs.create_organization(organization_name, slug)
            return members.add_member(org, user, Membership.Role.OWNER)
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_user_email":
            raise EmailTaken from exc
        raise


@dataclass(frozen=True)
class Issued:
    """What a login or a refresh hands out: an access token and a refresh token, each
    with the seconds it is valid for."""

    access_token: str = field(repr=False)
    expires_in: int
    refresh_token: str = field(repr=False)
    refresh_expires_in: int


def login(
    email: str, password: str, label: str = "", address: str | None = None
) -> Issued:
    """A new session for these credentials, and its first tokens.

    authenticate() hashes a password even when the email is unknown, so the two
    failures give the same answer in about the same time (an existing account's
    adds the login_failed INSERT). Too many wrong passwords for the email this
    minute: TooManyAttemptsError, before any check.
    """
    email = User.objects.normalize_email(email)
    attempt = _password_attempt(_email_key(email))
    user = authenticate(email=email, password=password)
    if user is None:
        known = User.objects.filter(email=email).values_list("pk", flat=True).first()
        if known is not None:
            record_event(
                known, AccountEvent.Action.LOGIN_FAILED, address, timezone.now()
            )
        raise InvalidCredentials
    _not_a_failure(attempt)
    return start_session(user, label, address)


@dataclass(frozen=True)
class _Attempt:
    key: str
    at: float


def _email_key(email: str) -> str:
    """/login's count: one per email, every address together. Keyed with the secret
    key, so the counters in Redis do not say whose they are."""
    digest = salted_hmac(
        "accounts.password-attempts", email, algorithm="sha256"
    ).hexdigest()
    return f"email:{digest}"


def _session_key(session_id: uuid.UUID) -> str:
    """/reauth's count: one per session, so nobody else's failures can stop its
    owner confirming the password."""
    return f"reauth:{session_id}"


def _password_attempt(key: str) -> _Attempt:
    """Count a password attempt under `key`, and refuse it once
    PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE wrong ones were made this minute.
    Counted before the check, so attempts at once cannot get past the limit."""
    attempt = _Attempt(key, attempts_clock())
    decision = ratelimit.fixed_window(
        attempt.key, settings.PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE, attempt.at
    )
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after)
    return attempt


def _not_a_failure(attempt: _Attempt) -> None:
    """The password was right: only wrong ones count."""
    ratelimit.give_back(attempt.key, attempt.at)


def start_session(
    user: User, label: str = "", address: str | None = None, now: datetime | None = None
) -> Issued:
    """A session for a user whose password was just checked: the session, its first
    refresh token and the `login` event, together. Logins of one person take turns,
    so that at most MAX_SESSIONS are open."""
    now = now or timezone.now()
    with transaction.atomic():
        _lock_person(user.pk)
        evicted = _make_room(user.pk, now)
        session = Session.objects.create(
            user=user,
            # Postgres text cannot hold NUL, which a client could send.
            label=label.replace("\x00", "")[:LABEL_MAX_LENGTH],
            created_at=now,
            last_used_at=now,
            expires_at=now + SESSION_LIFETIME,
        )
        refresh_token, row = _new_refresh_token(session.pk, session.expires_at, now)
        record_event(user.pk, AccountEvent.Action.LOGIN, address, now)
    for session_id in evicted:
        log.info(
            "session ended by the limit of %d",
            MAX_SESSIONS,
            extra={"user_id": user.pk, "session_id": str(session_id)},
        )
    claims = tokens.Claims(user.pk, session.pk, tokens.epoch_seconds(now), "password")
    return _issued(claims, refresh_token, row.expires_at, now)


def _lock_person(user_id: int) -> None:
    """Until the transaction ends. NO KEY: rows that reference the person, such as
    another session's events, can still be written meanwhile."""
    list(User.objects.select_for_update(no_key=True).filter(pk=user_id).values("pk"))


def _make_room(user_id: int, now: datetime) -> list[uuid.UUID]:
    """End the open sessions beyond the MAX_SESSIONS - 1 most recently used, so the
    new one is the MAX_SESSIONS-th. Returns the ones it ended."""
    ranked = _open_sessions_of(user_id, now).values_list("pk", flat=True)
    beyond = list(ranked[MAX_SESSIONS - 1 :])
    if not beyond:
        return []
    # Not one a logout ended meanwhile: logouts do not wait for the person's lock.
    _open_sessions_of(user_id, now).filter(pk__in=beyond).update(revoked_at=now)
    ended = Session.objects.filter(pk__in=beyond, revoked_at=now)
    return list(ended.values_list("pk", flat=True))


# Claims the token: of two requests with it, the second finds used_at set once the
# first commits, and updates nothing. The conditions on refresh_tokens are on the row
# being updated, so Postgres checks them again on its newest version.
_CLAIM = """
UPDATE refresh_tokens AS t SET used_at = %(now)s
FROM sessions AS s
WHERE t.token_hash = %(hash)s AND t.used_at IS NULL AND t.expires_at > %(now)s
  AND s.id = t.session_id AND s.revoked_at IS NULL AND s.expires_at > %(now)s
RETURNING t.id, s.id, s.user_id, s.created_at, s.expires_at
"""


def refresh(
    refresh_token: str, address: str | None = None, now: datetime | None = None
) -> Issued:
    """New tokens for a refresh token that is unused, unexpired and of an open
    session; the old one stops working. A token used before ends its session, which
    commits: never call this inside a transaction of the caller's."""
    now = now or timezone.now()
    digest = tokens.refresh_token_hash(refresh_token)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(_CLAIM, {"now": now, "hash": digest})
            claimed = cursor.fetchone()
        if claimed is not None:
            old_id, session_id, user_id, login_at, session_expires_at = claimed
            return _rotate(
                old_id, session_id, user_id, login_at, session_expires_at, now
            )
        reused = _end_session_of_reused(digest, address, now)
    # After the commit: the session stays revoked although the answer is an error.
    if reused is not None:
        log.warning(
            "refresh token reused: session revoked",
            extra={"user_id": reused.user_id, "session_id": str(reused.pk)},
        )
    raise InvalidRefreshToken


def _rotate(
    old_id: int,
    session_id: uuid.UUID,
    user_id: int,
    created_at: datetime,
    expires_at: datetime,
    now: datetime,
) -> Issued:
    # A revocation that committed since the claim read the session wins: no tokens.
    touched = Session.objects.filter(session_is_open(session_id, now)).update(
        last_used_at=now
    )
    if not touched:
        raise InvalidRefreshToken
    refresh_token, row = _new_refresh_token(session_id, expires_at, now)
    RefreshToken.objects.filter(pk=old_id).update(replaced_by=row)
    # auth_time stays the login's, and `via` says this token came from a refresh.
    claims = tokens.Claims(
        user_id, session_id, tokens.epoch_seconds(created_at), "refresh"
    )
    return _issued(claims, refresh_token, row.expires_at, now)


def _end_session_of_reused(
    digest: str, address: str | None, now: datetime
) -> Session | None:
    """If the token was used already, unexpired, in a session still open: revoke the
    session and write `refresh_reused`. Returns the session it revoked."""
    token = (
        RefreshToken.objects.select_related("session")
        .filter(token_hash=digest, used_at__isnull=False, expires_at__gt=now)
        .first()
    )
    if token is None:
        return None  # unknown, expired, or unused in an ended session
    # Two reuses at once revoke it once: the second finds revoked_at set.
    revoked = Session.objects.filter(session_is_open(token.session_id, now)).update(
        revoked_at=now
    )
    if not revoked:
        return None
    session = token.session
    record_event(session.user_id, AccountEvent.Action.REFRESH_REUSED, address, now)
    return session


@dataclass(frozen=True)
class Reissued:
    """What /reauth hands out: an access token of the same session, and the seconds it
    is valid for. The session's refresh token stays as it was."""

    access_token: str = field(repr=False)
    expires_in: int


def reauth(
    user: User,
    claims: tokens.Claims,
    password: str,
    address: str | None = None,
    now: datetime | None = None,
) -> Reissued:
    """A new access token of the caller's session that counts as a recent password,
    for the user's own password; `reauth` is written and the session's last use moves.
    A wrong one is a `reauth_failed` event, counted per session."""
    now = now or timezone.now()
    attempt = _password_attempt(_session_key(claims.session_id))
    if not user.check_password(password):
        record_event(user.pk, AccountEvent.Action.REAUTH_FAILED, address, now)
        raise InvalidPassword
    _not_a_failure(attempt)
    with transaction.atomic():
        # An ending that committed since the token was checked wins: no token.
        touched = Session.objects.filter(
            session_is_open(claims.session_id, now), user_id=user.pk
        ).update(last_used_at=now)
        if not touched:
            raise SessionEnded
        record_event(user.pk, AccountEvent.Action.REAUTH, address, now)
    confirmed = tokens.Claims(
        user.pk,
        claims.session_id,
        claims.auth_time,
        "password",
        reauth_time=tokens.epoch_seconds(now),
    )
    return Reissued(tokens.issue(confirmed, now), settings.PULSE_JWT_TTL_SECONDS)


def password_is_recent(claims: tokens.Claims, now: datetime | None = None) -> bool:
    """The token came from a password, and that login or the last /reauth is at most
    RECENT_PASSWORD old. A token from a refresh never is."""
    if claims.via != "password":
        return False
    typed = max(claims.auth_time, claims.reauth_time or 0)
    age = tokens.epoch_seconds(now or timezone.now()) - typed
    return age <= RECENT_PASSWORD.total_seconds()


def activity(user_id: int) -> QuerySet[AccountEvent]:
    """A person's account events, newest first, from every organization alike."""
    return AccountEvent.objects.filter(user_id=user_id).order_by("-at", "-pk")


def open_sessions(user_id: int, now: datetime | None = None) -> list[Session]:
    """A person's sessions neither revoked nor expired, most recently used first."""
    return list(_open_sessions_of(user_id, now or timezone.now()))


def _open_sessions_of(user_id: int, now: datetime) -> QuerySet[Session]:
    return Session.objects.filter(
        user_id=user_id, revoked_at__isnull=True, expires_at__gt=now
    ).order_by("-last_used_at", "-created_at", "-pk")


def log_out(
    user_id: int,
    session_id: uuid.UUID,
    address: str | None = None,
    now: datetime | None = None,
) -> None:
    """End the caller's own session and write `logout`. One already ended, by a
    logout racing this one, is left as it was, and nothing is written."""
    try:
        end_session(user_id, session_id, address, now)
    except NoSuchSession:
        pass


def end_session(
    user_id: int,
    session_id: uuid.UUID,
    address: str | None = None,
    now: datetime | None = None,
) -> None:
    """End one open session of this person and write `logout`. Raises NoSuchSession
    for one that is unknown, ended or someone else's."""
    now = now or timezone.now()
    with transaction.atomic():
        ended = Session.objects.filter(
            session_is_open(session_id, now), user_id=user_id
        ).update(revoked_at=now)
        if not ended:
            raise NoSuchSession
        record_event(user_id, AccountEvent.Action.LOGOUT, address, now)


def log_out_everywhere(
    user_id: int, address: str | None = None, now: datetime | None = None
) -> int:
    """End every open session of this person and write one `logout`. Returns how
    many ended."""
    now = now or timezone.now()
    with transaction.atomic():
        ended = _open_sessions_of(user_id, now).update(revoked_at=now)
        if ended:
            record_event(user_id, AccountEvent.Action.LOGOUT, address, now)
    return ended


def delete_ended_sessions(now: datetime | None = None) -> int:
    """Delete the sessions revoked or expired more than ENDED_SESSION_KEPT ago; their
    refresh tokens go with them in the database. Returns how many."""
    now = now or timezone.now()
    before = now - ENDED_SESSION_KEPT
    deleted, _ = Session.objects.filter(
        Q(revoked_at__lt=before) | Q(expires_at__lt=before)
    ).delete()
    log.info("deleted %d ended sessions", deleted)
    return deleted


def end_every_session(now: datetime | None = None) -> int:
    """Revoke every open session: everyone logs in again. No account event: those
    record what a person did. Returns how many ended."""
    now = now or timezone.now()
    ended = Session.objects.filter(revoked_at__isnull=True, expires_at__gt=now)
    count = ended.update(revoked_at=now)
    log.warning("every open session ended: %d", count)
    return count


def _new_refresh_token(
    session_id: uuid.UUID, session_expires_at: datetime, now: datetime
) -> tuple[str, RefreshToken]:
    """A new refresh token of the session: the token, and its row, which holds only
    its hash."""
    token = tokens.new_refresh_token()
    row = RefreshToken.objects.create(
        session_id=session_id,
        token_hash=tokens.refresh_token_hash(token),
        created_at=now,
        expires_at=min(now + REFRESH_TOKEN_LIFETIME, session_expires_at),
    )
    return token, row


def _issued(
    claims: tokens.Claims,
    refresh_token: str,
    refresh_expires_at: datetime,
    now: datetime,
) -> Issued:
    return Issued(
        access_token=tokens.issue(claims, now),
        expires_in=settings.PULSE_JWT_TTL_SECONDS,
        refresh_token=refresh_token,
        refresh_expires_in=int((refresh_expires_at - now).total_seconds()),
    )


def record_event(
    user_id: int, action: AccountEvent.Action, address: str | None, now: datetime
) -> None:
    """One account event, with the request's id. An address that is not one, which
    a proxy could forward, is stored as none."""
    try:
        ipaddress.ip_address(address or "")
    except ValueError:
        address = None
    AccountEvent.objects.create(
        user_id=user_id,
        action=action,
        address=address,
        request_id=logs.request_id.get() or "",
        at=now,
    )
