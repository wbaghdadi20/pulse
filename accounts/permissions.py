from typing import TYPE_CHECKING, cast

from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.settings import api_settings

from . import services
from .authentication import current_access

if TYPE_CHECKING:
    from rest_framework.views import APIView


class RecentPassword(BasePermission):
    """Every sensitive action: 403 reauth_required without a recent password. Without
    a token it refuses like IsAuthenticated, a 401, wherever it is listed. A need
    known only after a lookup calls services.require_recent_password in the
    service."""

    def has_permission(self, request: Request, view: "APIView") -> bool:
        if not (request.user and request.user.is_authenticated):
            return False
        services.require_recent_password(current_access(request).claims)
        return True


def sensitive(*role_checks: type[BasePermission]) -> list[type[BasePermission]]:
    """The permission_classes of a sensitive action: the defaults, then its role
    checks, then RecentPassword, so a role that may not act gets its own 403."""
    defaults = cast(list[type[BasePermission]], api_settings.DEFAULT_PERMISSION_CLASSES)
    return [*defaults, *role_checks, RecentPassword]
