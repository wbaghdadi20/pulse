"""Access tokens, a JWT signed with PULSE_JWT_SECRET that names a user and a session
until it expires; and refresh tokens, random strings of which only a hash is kept."""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, cast

import jwt
from django.conf import settings
from django.utils import timezone


class InvalidToken(Exception):
    """Not ours, tampered with, expired, or missing a claim."""


# Fixed on both sides. Reading the algorithm from the token would let its sender pick it.
ALGORITHM = "HS256"
REQUIRED = ["sub", "sid", "auth_time", "via", "iat", "exp"]
Via = Literal["password", "refresh"]
VIAS: tuple[Via, ...] = ("password", "refresh")


@dataclass(frozen=True)
class Claims:
    user_id: int
    session_id: uuid.UUID
    auth_time: int  # seconds since the epoch, as JWT dates are
    via: Via
    reauth_time: int | None = None
    mfa_time: int | None = None


def issue(claims: Claims, now: datetime | None = None) -> str:
    now = now or timezone.now()
    payload = {
        "sub": str(claims.user_id),
        "sid": str(claims.session_id),
        "auth_time": claims.auth_time,
        "via": claims.via,
        "iat": now,
        "exp": now + timedelta(seconds=settings.PULSE_JWT_TTL_SECONDS),
    }
    if claims.reauth_time is not None:
        payload["reauth_time"] = claims.reauth_time
    if claims.mfa_time is not None:
        payload["mfa_time"] = claims.mfa_time
    return jwt.encode(payload, settings.PULSE_JWT_SECRET, algorithm=ALGORITHM)


def verify(token: str) -> Claims:
    """The claims of a token Pulse issued and that has not expired. Raises
    InvalidToken for anything else, a token without `sid` among them."""
    try:
        payload = jwt.decode(
            token,
            settings.PULSE_JWT_SECRET,
            algorithms=[ALGORITHM],
            options={"require": REQUIRED},
        )
        sub, sid = payload["sub"], payload["sid"]
        auth_time, iat, via = payload["auth_time"], payload["iat"], payload["via"]
        # Exactly as issue() writes them: one spelling of each, so nothing reads a
        # claim differently from how it was checked.
        if not (isinstance(sub, str) and sub.isascii() and sub.isdigit()):
            raise InvalidToken
        if not isinstance(sid, str) or str(uuid.UUID(sid)) != sid:
            raise InvalidToken
        if type(auth_time) is not int or not 0 < auth_time <= iat or via not in VIAS:
            raise InvalidToken
        # Only /reauth writes reauth_time, and a code typed for this token mfa_time:
        # after the login, and never on a refresh's token.
        reauth_time = _typed_time(payload, "reauth_time", auth_time, iat, via)
        mfa_time = _typed_time(payload, "mfa_time", auth_time, iat, via)
        return Claims(
            int(sub), uuid.UUID(sid), auth_time, cast(Via, via), reauth_time, mfa_time
        )
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError) as exc:
        raise InvalidToken from exc


def _typed_time(
    payload: dict[str, object], name: str, auth_time: int, iat: int, via: str
) -> int | None:
    if name not in payload:
        return None
    moment = payload[name]
    if type(moment) is not int or not auth_time <= moment <= iat or via != "password":
        raise InvalidToken
    return moment


def epoch_seconds(moment: datetime) -> int:
    return int(moment.timestamp())


def new_refresh_token() -> str:
    return secrets.token_urlsafe(32)


def refresh_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
