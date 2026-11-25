from typing import TYPE_CHECKING, cast

from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.settings import api_settings

from . import services
from .authentication import Access
from .errors import ReauthRequired

if TYPE_CHECKING:
    from rest_framework.views import APIView


def require_recent_password(request: Request) -> None:
    """ReauthRequired unless the request's token is a recent password: at a login or
    by POST /reauth in the last 5 minutes, never from a refresh."""
    access = request.auth
    if not isinstance(access, Access) or not services.password_is_recent(access.claims):
        raise ReauthRequired


class RecentPassword(BasePermission):
    """Every sensitive action: 403 reauth_required without a recent password. Without
    a token it refuses like IsAuthenticated, a 401, wherever it is listed."""

    def has_permission(self, request: Request, view: "APIView") -> bool:
        if not (request.user and request.user.is_authenticated):
            return False
        require_recent_password(request)
        return True


def sensitive(*role_checks: type[BasePermission]) -> list[type[BasePermission]]:
    """The permission_classes of a sensitive action: the defaults, then its role
    checks, then RecentPassword, so a role that may not act gets its own 403."""
    defaults = cast(list[type[BasePermission]], api_settings.DEFAULT_PERMISSION_CLASSES)
    return [*defaults, *role_checks, RecentPassword]
