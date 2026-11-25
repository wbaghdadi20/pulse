from dataclasses import dataclass

from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request

from orgs.models import Membership
from orgs.services import active_membership
from orgs.tenancy import request_schema

from . import tokens
from .models import Session, User, session_is_open

KEYWORD = "Bearer"
# One message: which check failed is nothing a caller needs to know.
INVALID = "Invalid or expired token."


@dataclass(frozen=True)
class Access:
    """request.auth: what the access token says, and inside /t/<slug>/ the caller's
    active membership there, or None."""

    claims: tokens.Claims
    membership: Membership | None


class JWTAuthentication(BaseAuthentication):
    """`Authorization: Bearer <token>` becomes request.user and request.auth, an
    Access, while the token's session is open.

    No such header: None, and IsAuthenticated answers 401. A header that is there
    but wrong raises, so a bad token is never treated as "not logged in".
    """

    def authenticate(self, request: Request) -> tuple[User, Access] | None:
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != KEYWORD.lower().encode():
            return None
        claims = self._claims(parts[1:])
        if claims is None:
            raise AuthenticationFailed(INVALID)
        now = timezone.now()
        schema = request_schema(request._request)
        if schema is not None:
            # A member: the user, the organization and the session check, one query.
            membership = active_membership(
                claims.user_id, schema, claims.session_id, now
            )
            if membership is not None:
                assert membership.user is not None, "active() has a user"
                return membership.user, Access(claims, membership)
        # The session is read with the user: a revoked or expired one, or an account
        # deleted since login, is rejected. Inside a tenant, IsMember turns a
        # non-member away.
        session = (
            Session.objects.select_related("user")
            .filter(session_is_open(claims.session_id, now), user_id=claims.user_id)
            .first()
        )
        if session is None:
            raise AuthenticationFailed(INVALID)
        return session.user, Access(claims, None)

    def authenticate_header(self, request: Request) -> str:
        # Without this DRF answers a missing or bad token with 403 instead of 401.
        return KEYWORD

    @staticmethod
    def _claims(credentials: list[bytes]) -> tokens.Claims | None:
        if len(credentials) != 1:
            return None
        try:
            return tokens.verify(credentials[0].decode())
        except (tokens.InvalidToken, UnicodeError):
            return None


def current_user(request: Request) -> User:
    """request.user as a User. IsAuthenticated has already turned anonymous callers away."""
    user = request.user
    assert isinstance(user, User)
    return user


def current_access(request: Request) -> Access:
    """request.auth as an Access. IsAuthenticated has already turned anonymous callers
    away, and JWTAuthentication is the only way in."""
    access = request.auth
    assert isinstance(access, Access)
    return access
