"""Accounts and their sessions. Why sessions rotate their refresh tokens and end a
session on reuse, and what counts as a recent password: docs/adr/0030-sessions.md."""

import ipaddress
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q, QuerySet
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.crypto import salted_hmac

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core import logs, ratelimit
from core.db import delete_at_once, violated_constraint
from core.errors import TooManyAttemptsError
from orgs import invites, members, operator_log
from orgs import services as orgs
from orgs.models import Membership
from orgs.operator_log import OperatorAction
from orgs.policy import Actor, SecondFactor
from orgs.tenancy import in_schema

from . import challenge, mfa, mfa_notices, recovery, tokens
from .authentication import Access
from .errors import (
    ChallengeExpired,
    CodeRequired,
    EmailTaken,
    InvalidCredentials,
    InvalidLoginCode,
    InvalidMfaCode,
    InvalidPassword,
    InvalidRefreshToken,
    MfaCodeRequired,
    NoSuchSession,
    ReauthRequired,
    SessionEnded,
    SignupClosed,
)
from .models import (
    LABEL_MAX_LENGTH,
    SESSION_IDLE_LIFETIME,
    SESSION_LIFETIME,
    AccountEvent,
    RefreshToken,
    Session,
    User,
    is_open,
    is_revocable,
    session_is_open,
)

REFRESH_TOKEN_LIFETIME = timedelta(days=30)
MAX_SESSIONS = 10
MAX_SESSIONS_WITH_THOSE_IN_USE = 20
ENDED_SESSION_KEPT = timedelta(days=30)
ACCOUNT_EVENT_KEPT = timedelta(days=90)
RECENT_PASSWORD = timedelta(minutes=5)
MAX_WRONG_REAUTHS_IN_A_ROW = 10

log = logging.getLogger(__name__)
# The clock of the wrong-password counts' minute; tests pin it.
attempts_clock: Callable[[], float] = time.time


def require_open_signup() -> None:
    if settings.PULSE_SIGNUP != "open":
        raise SignupClosed


def signup(email: str, password: str, organization_name: str, slug: str) -> Membership:
    """The account, its organization with the organization's schema, and the
    account's owner membership there: all of it, or none of it."""
    require_open_signup()
    orgs.check_slug(slug)
    try:
        # Bounded from the first statement: the user's INSERT can wait on another
        # signup's uncommitted row with the same email.
        with transaction.atomic(), orgs.bounded_lock_waits():
            user = User.objects.create_user(email, password)
            org = orgs.create_organization(
                organization_name, slug, by="signup", owner_user_id=user.pk
            )
            membership = members.add_member(org, user, Membership.Role.OWNER)
            with in_schema(org.schema_name):
                audit.record(
                    Actor.of(membership, SecondFactor.NOT_ENROLLED),
                    Audited.ORGANIZATION_CREATED,
                    Target.organization(),
                    after={"name": org.name, "slug": org.slug},
                    subject=user.email,
                )
            return membership
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_user_email":
            raise EmailTaken from exc
        raise


def signup_by_invite(email: str, password: str, invite_token: str) -> Membership:
    """The account, and its membership in the invite's organization with the
    invite's role: no organization is made. The invite is used, once; all of it, or
    none."""
    now = timezone.now()
    try:
        # As signup: a wait on another signup with the same email is bounded.
        with transaction.atomic(), orgs.bounded_lock_waits():
            invite = invites.claim(invite_token, email, "invite_token", now)
            user = User.objects.create_user(email, password)
            membership = invites.join(invite, user, now)
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_user_email":
            raise EmailTaken from exc
        raise
    invites.log_joined(invite, membership)
    return membership


@dataclass(frozen=True)
class Issued:
    access_token: str = field(repr=False)
    expires_in: int
    refresh_token: str = field(repr=False)
    refresh_expires_in: int


def login(
    email: str,
    password: str,
    label: str = "",
    address: str | None = None,
    recovery_proof: str | None = None,
) -> Issued:
    """authenticate() hashes a password even when the email is unknown, so the two
    failures give the same answer in about the same time; a known email's also
    writes login_failed, about 2 ms more (SECURITY.md). A live recovery proof of the
    email skips its wrong-password count; any other is an ordinary login. An account
    with a second factor gets a challenge instead of tokens: login_with_code."""
    email = User.objects.normalize_email(email)
    claim = (
        recovery.claim_attempt(recovery_proof, email, timezone.now())
        if recovery_proof is not None
        else None
    )
    attempt = None if claim else _password_attempt(_email_key(email))
    user = authenticate(email=email, password=password)
    if user is None:
        known = User.objects.filter(email=email).values_list("pk", flat=True).first()
        if known is not None:
            record_event(
                known, AccountEvent.Action.LOGIN_FAILED, address, timezone.now()
            )
        raise InvalidCredentials
    if attempt is not None:
        _not_a_failure(attempt)
    factor_id = mfa.confirmed_factor_id(user.pk)
    if factor_id is not None:
        token = challenge.issue(
            user, factor_id, claim.proof_id if claim is not None else None
        )
        record_event(
            user.pk, AccountEvent.Action.MFA_CODE_REQUIRED, address, timezone.now()
        )
        raise MfaCodeRequired(token)
    if claim is not None:
        try:
            return start_session(user, label, address, proof=claim)
        except recovery.ProofGone:
            # Spent or ended since the claim: from here an ordinary login, so the
            # proof works once.
            _not_a_failure(_password_attempt(_email_key(email)))
    return start_session(user, label, address)


def login_with_code(
    token: str, code: str, label: str = "", address: str | None = None
) -> Issued:
    """The second step of a login: the challenge /login answered and a code
    (normalized). A dead challenge (unknown, used, expired, made before a password
    change or for a factor since removed or replaced) answers one way, uncounted; a
    wrong code leaves it usable until it expires."""
    now = timezone.now()
    pending = challenge.pending(token)
    if pending is None:
        raise ChallengeExpired
    attempt = mfa.count_attempt(pending.user_id)
    used: mfa.Used | None = None
    try:
        with transaction.atomic():
            lock_person(pending.user_id)
            user = User.objects.filter(pk=pending.user_id).first()
            if (
                user is None
                or challenge.password_mark(user) != pending.password_mark
                or mfa.confirmed_factor_id(user.pk) != pending.factor_id
            ):
                raise ChallengeExpired
            used = mfa.spend(user.pk, code)
            if used is not None:
                if not challenge.spend(token):
                    raise ChallengeExpired
                issued = _proven_session(user, label, address, now, pending.proof_id)
                if used is mfa.Used.RECOVERY_CODE:
                    mfa_notices.queue(
                        record_event(
                            user.pk,
                            AccountEvent.Action.MFA_RECOVERY_CODE_USED,
                            address,
                            now,
                        )
                    )
    except ChallengeExpired:
        mfa.not_a_failure(attempt)
        raise
    if used is None:
        record_event(user.pk, AccountEvent.Action.MFA_CODE_FAILED, address, now)
        raise InvalidLoginCode
    mfa.not_a_failure(attempt)
    return issued


def _proven_session(
    user: User, label: str, address: str | None, now: datetime, proof_id: int | None
) -> Issued:
    """Inside the caller's transaction: a failed start rolls back to here only."""
    if proof_id is not None:
        try:
            return start_session(
                user,
                label,
                address,
                now,
                proof=recovery.Claim(proof_id, user.pk),
                proven=True,
            )
        except recovery.ProofGone:
            # As at /login: from here an ordinary login, so the proof works once.
            _not_a_failure(_password_attempt(_email_key(user.email)))
    return start_session(user, label, address, now, proven=True)


@dataclass(frozen=True)
class _Attempt:
    key: str
    at: float


def _email_key(email: str) -> str:
    digest = salted_hmac(
        "accounts.password-attempts", email, algorithm="sha256"
    ).hexdigest()
    return f"email:{digest}"


def _session_key(session_id: uuid.UUID) -> str:
    return f"reauth:{session_id}"


def _password_attempt(key: str) -> _Attempt:
    attempt = _Attempt(key, attempts_clock())
    decision = ratelimit.fixed_window(
        attempt.key, settings.PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE, attempt.at
    )
    if not decision.allowed:
        raise TooManyAttemptsError(decision.retry_after)
    return attempt


def _not_a_failure(attempt: _Attempt) -> None:
    ratelimit.give_back(attempt.key, attempt.at)


def start_session(
    user: User,
    label: str = "",
    address: str | None = None,
    now: datetime | None = None,
    *,
    proof: recovery.Claim | None = None,
    proven: bool = False,
) -> Issued:
    """A session for a user whose password was just checked, spending the recovery
    proof it was claimed with, if any: recovery.ProofGone if that is no longer live,
    InvalidCredentials if the password changed since it was checked. `proven`: a
    second factor's code was checked for it too."""
    now = now or timezone.now()
    with transaction.atomic():
        lock_person(user.pk)
        # A password reset may have committed since this password was checked.
        if not User.objects.filter(pk=user.pk, password=user.password).exists():
            raise InvalidCredentials
        if proof is not None:
            recovery.spend(proof, user.pk, now)
        evicted = _make_room(user.pk, now)
        session = Session.objects.create(
            user=user,
            # Postgres text cannot hold NUL, which a client could send.
            label=label.replace("\x00", "")[:LABEL_MAX_LENGTH],
            created_at=now,
            last_used_at=now,
            expires_at=now + SESSION_LIFETIME,
            # On the database's clock, as the factor's confirmed_at it is compared to.
            mfa_at=Now() if proven else None,
        )
        refresh_token, row = _new_refresh_token(session.pk, session.expires_at, now)
        record_event(user.pk, AccountEvent.Action.LOGIN, address, now)
        if proof is not None:
            record_event(user.pk, AccountEvent.Action.RECOVERY_LOGIN, address, now)
    if proof is not None:
        recovery.log_used(proof, session.pk)
    for session_id in evicted:
        log.info(
            "session ended by the limit of %d",
            MAX_SESSIONS,
            extra={"user_id": user.pk, "session_id": str(session_id)},
        )
    logged_in = tokens.epoch_seconds(now)
    claims = tokens.Claims(
        user.pk,
        session.pk,
        logged_in,
        "password",
        mfa_time=logged_in if proven else None,
    )
    return _issued(claims, refresh_token, row.expires_at, now)


def lock_person(user_id: int) -> None:
    list(User.objects.select_for_update(no_key=True).filter(pk=user_id).values("pk"))


def _make_room(user_id: int, now: datetime) -> list[uuid.UUID]:
    # Whatever issues an access token sets last_used_at: a session used within one
    # token lifetime may hold one still in use.
    in_use_since = now - timedelta(seconds=settings.PULSE_JWT_TTL_SECONDS)
    ranked = list(_open_sessions_of(user_id, now).values_list("pk", flat=True))
    beyond, past_ceiling = (
        ranked[MAX_SESSIONS - 1 :],
        ranked[MAX_SESSIONS_WITH_THOSE_IN_USE - 1 :],
    )
    if not beyond:
        return []
    # Not one a logout ended meanwhile, nor one a refresh used meanwhile: logouts
    # and refreshes do not wait for the person's lock, and Postgres checks these
    # conditions again on a row another transaction changed.
    _open_sessions_of(user_id, now).filter(
        Q(last_used_at__lte=in_use_since) | Q(pk__in=past_ceiling), pk__in=beyond
    ).update(revoked_at=now)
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
  AND s.last_used_at > %(unused_since)s
RETURNING s.id, s.user_id, s.created_at, s.expires_at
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
            cursor.execute(
                _CLAIM,
                {
                    "now": now,
                    "unused_since": now - SESSION_IDLE_LIFETIME,
                    "hash": digest,
                },
            )
            claimed = cursor.fetchone()
        if claimed is not None:
            session_id, user_id, login_at, session_expires_at = claimed
            return _rotate(session_id, user_id, login_at, session_expires_at, now)
        reused = _end_session_of_reused(digest, address, now)
    # After the commit: the session stays revoked although the answer is an error.
    if reused is not None:
        log.warning(
            "refresh token reused: session revoked",
            extra={"user_id": reused.user_id, "session_id": str(reused.pk)},
        )
    raise InvalidRefreshToken


def _rotate(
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
    claims = tokens.Claims(
        user_id, session_id, tokens.epoch_seconds(created_at), "refresh"
    )
    return _issued(claims, refresh_token, row.expires_at, now)


def _end_session_of_reused(
    digest: str, address: str | None, now: datetime
) -> Session | None:
    token = (
        RefreshToken.objects.select_related("session")
        .filter(token_hash=digest, used_at__isnull=False, expires_at__gt=now)
        .first()
    )
    if token is None:
        return None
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
    access_token: str = field(repr=False)
    expires_in: int


def reauth(
    user: User,
    claims: tokens.Claims,
    password: str,
    code: str | None = None,
    address: str | None = None,
    now: datetime | None = None,
) -> Reissued:
    """The password again, and for an account with a second factor a code
    (normalized), which also proves the session: the wrong password's 403 first,
    then a missing code's 400, then a wrong code's 403. Too many wrong passwords in
    a row end the session, which commits: never call this inside a transaction of
    the caller's."""
    now = now or timezone.now()
    attempt = _password_attempt(_session_key(claims.session_id))
    session = _open_session(user.pk, claims.session_id, now)
    # Guesses sent at once are all checked, some after another ended the session:
    # then a right one and a wrong one answer the same.
    if not user.check_password(password):
        if not _count_wrong_reauth(user.pk, claims.session_id, address, now):
            raise SessionEnded
        raise InvalidPassword
    _not_a_failure(attempt)
    if not session.update(failed_reauths=0):
        raise SessionEnded
    enrolled = mfa.is_enrolled(user.pk)
    if enrolled and code is None:
        raise CodeRequired
    code_attempt = mfa.count_attempt(user.pk) if enrolled else None
    used: mfa.Used | None = None
    with transaction.atomic():
        if code_attempt is not None and code is not None:
            # A replacement confirming meanwhile deletes the codes this spends.
            lock_person(user.pk)
            used = mfa.spend(user.pk, code)
        if code_attempt is None or used is not None:
            # An ending that committed since the token was checked wins: no token.
            proven = {"mfa_at": Now()} if used is not None else {}
            if not session.update(last_used_at=now, **proven):
                raise SessionEnded
            record_event(user.pk, AccountEvent.Action.REAUTH, address, now)
            if used is mfa.Used.RECOVERY_CODE:
                mfa_notices.queue(
                    record_event(
                        user.pk,
                        AccountEvent.Action.MFA_RECOVERY_CODE_USED,
                        address,
                        now,
                    )
                )
    if code_attempt is not None and used is None:
        record_event(user.pk, AccountEvent.Action.MFA_CODE_FAILED, address, now)
        raise InvalidMfaCode
    if code_attempt is not None:
        mfa.not_a_failure(code_attempt)
    typed = tokens.epoch_seconds(now)
    confirmed = tokens.Claims(
        user.pk,
        claims.session_id,
        claims.auth_time,
        "password",
        reauth_time=typed,
        mfa_time=typed if used is not None else None,
    )
    return Reissued(tokens.issue(confirmed, now), settings.PULSE_JWT_TTL_SECONDS)


def _open_session(
    user_id: int, session_id: uuid.UUID, now: datetime
) -> QuerySet[Session]:
    return Session.objects.filter(session_is_open(session_id, now), user_id=user_id)


def _count_wrong_reauth(
    user_id: int, session_id: uuid.UUID, address: str | None, now: datetime
) -> bool:
    """False when the session had ended meanwhile."""
    session = _open_session(user_id, session_id, now)
    with transaction.atomic():
        counted = session.update(failed_reauths=F("failed_reauths") + 1)
        ended = session.filter(failed_reauths__gte=MAX_WRONG_REAUTHS_IN_A_ROW).update(
            revoked_at=now
        )
        record_event(user_id, AccountEvent.Action.REAUTH_FAILED, address, now)
        if ended:
            record_event(
                user_id, AccountEvent.Action.REAUTH_SESSION_ENDED, address, now
            )
    if ended:
        log.warning(
            "%d wrong passwords in a row: session revoked",
            MAX_WRONG_REAUTHS_IN_A_ROW,
            extra={"user_id": user_id, "session_id": str(session_id)},
        )
    return bool(counted)


def password_is_recent(access: Access, now: datetime | None = None) -> bool:
    """A password typed for this access token in the last 5 minutes, at a login or
    /reauth; for an account with a second factor, a code of that factor typed for it
    in the same 5 minutes too: a code of a factor since replaced counts for nothing
    (docs/adr/0056). Never for a refresh's token."""
    claims = access.claims
    if claims.via != "password":
        return False
    at = tokens.epoch_seconds(now or timezone.now())
    typed = max(claims.auth_time, claims.reauth_time or 0)
    if at - typed > RECENT_PASSWORD.total_seconds():
        return False
    if access.factor is SecondFactor.NOT_ENROLLED:
        return True
    return (
        access.factor is SecondFactor.PROVEN
        and claims.mfa_time is not None
        and at - claims.mfa_time <= RECENT_PASSWORD.total_seconds()
    )


def require_recent_password(access: Access) -> None:
    if not password_is_recent(access):
        raise ReauthRequired


def require_recent_password_under_lock(
    access: Access, now: datetime | None = None
) -> None:
    """require_recent_password() on the session's proof read again. The caller holds
    the person's lock: a factor confirmed after the request was let in counts, as
    the factor the caller then changes."""
    now = now or timezone.now()
    session = mfa.with_second_factor(
        Session.objects.filter(
            session_is_open(access.claims.session_id, now),
            user_id=access.claims.user_id,
        )
    ).first()
    if session is None:
        raise SessionEnded
    require_recent_password(replace(access, factor=mfa.state_of(session)))


def activity(user_id: int) -> QuerySet[AccountEvent]:
    return AccountEvent.objects.filter(user_id=user_id).order_by("-at", "-pk")


def open_sessions(user_id: int, now: datetime | None = None) -> list[Session]:
    return list(_open_sessions_of(user_id, now or timezone.now()))


def _open_sessions_of(user_id: int, now: datetime) -> QuerySet[Session]:
    return Session.objects.filter(is_open(now), user_id=user_id).order_by(
        "-last_used_at", "-created_at", "-pk"
    )


def log_out(
    user_id: int,
    session_id: uuid.UUID,
    address: str | None = None,
    now: datetime | None = None,
) -> None:
    """One already ended, by a logout racing this one, is left as it was, and nothing
    is written."""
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
    now = now or timezone.now()
    with transaction.atomic():
        ended = Session.objects.filter(is_revocable(now), user_id=user_id).update(
            revoked_at=now
        )
        if ended:
            record_event(user_id, AccountEvent.Action.LOGOUT, address, now)
    return ended


def delete_ended_sessions(now: datetime | None = None) -> int:
    now = now or timezone.now()
    before = now - ENDED_SESSION_KEPT
    deleted = delete_at_once(
        Session.objects.filter(
            Q(revoked_at__lt=before)
            | Q(expires_at__lt=before)
            | Q(last_used_at__lt=before - SESSION_IDLE_LIFETIME)
        )
    )
    log.info("deleted %d ended sessions", deleted)
    return deleted


def delete_old_account_events(now: datetime | None = None) -> int:
    now = now or timezone.now()
    deleted = delete_at_once(
        AccountEvent.objects.filter(at__lt=now - ACCOUNT_EVENT_KEPT)
    )
    log.info("deleted %d account events", deleted)
    return deleted


def end_every_session(operator: str, ran_by: str, now: datetime | None = None) -> int:
    now = now or timezone.now()
    with transaction.atomic():
        count = Session.objects.filter(is_revocable(now)).update(revoked_at=now)
        operator_log.record(
            operator,
            OperatorAction.SESSIONS_ENDED,
            organization=None,
            changes={"sessions_ended": count},
            ran_by=ran_by,
        )
    log.warning("every open session ended: %d", count)
    return count


def _new_refresh_token(
    session_id: uuid.UUID, session_expires_at: datetime, now: datetime
) -> tuple[str, RefreshToken]:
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
) -> AccountEvent:
    """An address that is not one, which a proxy could forward, is stored as none."""
    try:
        ipaddress.ip_address(address or "")
    except ValueError:
        address = None
    return AccountEvent.objects.create(
        user_id=user_id,
        action=action,
        address=address,
        request_id=logs.request_id.get() or "",
        at=now,
    )
