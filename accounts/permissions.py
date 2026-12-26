from typing import TYPE_CHECKING, cast

from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.settings import api_settings

from orgs.errors import KeyNotAllowed
from orgs.permissions import current_key

from . import services
from .authentication import current_access

if TYPE_CHECKING:
    from rest_framework.views import APIView


class RecentPassword(BasePermission):
    """Every sensitive action: 403 reauth_required without a recent password, 403
    key_not_allowed for an API key, which has none. Without a token it refuses like
    IsAuthenticated, a 401, wherever it is listed. Which
    organization actions are sensitive: orgs.policy.RECENT_PASSWORD, which a service
    asks itself when the need is known only after a lookup."""

    def has_permission(self, request: Request, view: APIView) -> bool:
        if not (request.user and request.user.is_authenticated):
            return False
        if current_key(request) is not None:
            raise KeyNotAllowed
        services.require_recent_password(current_access(request))
        return True


def sensitive(*role_checks: type[BasePermission]) -> list[type[BasePermission]]:
    """The permission_classes of a sensitive action: the defaults, then its role
    checks, then RecentPassword, so a role that may not act gets its own 403."""
    defaults = cast(list[type[BasePermission]], api_settings.DEFAULT_PERMISSION_CLASSES)
    return [*defaults, *role_checks, RecentPassword]
