from functools import cache
from typing import TYPE_CHECKING, ClassVar

from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from . import policy
from .models import Membership
from .tenancy import request_schema

if TYPE_CHECKING:
    # As in core/throttling.py: rest_framework.views imports this module while loading.
    from rest_framework.views import APIView


class IsMember(BasePermission):
    """Inside /t/<slug>/, only an active member of that organization gets past. Anyone
    else gets 404, as if it did not exist. After IsAuthenticated: no token is a 401."""

    def has_permission(self, request: Request, view: "APIView") -> bool:
        schema = request_schema(request._request)
        if schema is None:
            return True
        membership = getattr(request.auth, "membership", None)
        if (
            not isinstance(membership, Membership)
            or membership.organization.schema_name != schema
        ):
            raise NotFound()
        return True


def current_membership(request: Request) -> Membership:
    """The caller's membership in this organization, from request.auth (an
    accounts.authentication.Access). IsMember has already turned non-members away,
    so inside /t/<slug>/ there always is one."""
    membership = getattr(request.auth, "membership", None)
    assert isinstance(membership, Membership)
    return membership


class _Allows(BasePermission):
    action: ClassVar[policy.Action]

    def has_permission(self, request: Request, view: "APIView") -> bool:
        policy.require(current_membership(request), self.action)
        return True


@cache
def Allows(action: policy.Action) -> type[BasePermission]:
    """The permission class for `action`, named like one since it is used as one:
    403 role_not_allowed unless the caller's role allows it. After IsMember, where
    `sensitive(Allows(...))` and the defaults put it."""
    return type(f"Allows({action})", (_Allows,), {"action": action})
