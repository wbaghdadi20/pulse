"""Accounts and their sessions."""

import ipaddress
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import IntegrityError, transaction
from django.utils import timezone

from core import logs
from core.db import violated_constraint
from orgs import services as orgs
from orgs.models import Membership

from . import tokens
from .errors import EmailTaken, InvalidCredentials
from .models import (
    LABEL_MAX_LENGTH,
    AccountEvent,
    RefreshToken,
    Session,
    User,
)

# A login lasts this long, however much it is used.
SESSION_LIFETIME = timedelta(days=30)
# A refresh token's longest life; its session's end comes first when sooner.
REFRESH_TOKEN_LIFETIME = timedelta(days=30)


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
            return orgs.add_member(org, user, Membership.Role.OWNER)
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_user_email":
            raise EmailTaken from exc
        raise


@dataclass(frozen=True)
class Issued:
    """What a login hands out: an access token and a refresh token, each with the
    seconds it is valid for."""

    access_token: str = field(repr=False)
    expires_in: int
    refresh_token: str = field(repr=False)
    refresh_expires_in: int


def login(
    email: str, password: str, label: str = "", address: str | None = None
) -> Issued:
    """A new session for these credentials, and its first tokens.

    authenticate() hashes a password even when the email is unknown, so the two
    failures take the same time as well as giving the same answer.
    """
    user = authenticate(email=User.objects.normalize_email(email), password=password)
    if user is None:
        raise InvalidCredentials
    return start_session(user, label, address)


def start_session(
    user: User, label: str = "", address: str | None = None, now: datetime | None = None
) -> Issued:
    """A session for a user whose password was just checked: the session, its first
    refresh token and the `login` event, together."""
    now = now or timezone.now()
    with transaction.atomic():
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
    claims = tokens.Claims(user.pk, session.pk, tokens.epoch_seconds(now), "password")
    return _issued(claims, refresh_token, row.expires_at, now)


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
