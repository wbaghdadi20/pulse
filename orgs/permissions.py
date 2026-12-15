from functools import cache
from typing import TYPE_CHECKING, ClassVar

from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from apikeys.authentication import KeyAccess

from .errors import KeyNotAllowed
from .models import Membership
from .policy import Action, Actor, SecondFactor, require, require_role
from .tenancy import request_schema

if TYPE_CHECKING:
    # As in core/throttling.py: rest_framework.views imports this module while loading.
    from rest_framework.views import APIView


class IsMember(BasePermission):
    """Inside /t/<slug>/, only an active member of that organization, or a key of it,
    gets past. Anyone else gets 404, as if it did not exist. After IsAuthenticated:
    no token is a 401."""

    def has_permission(self, request: Request, view: APIView) -> bool:
        schema = request_schema(request._request)
        if schema is None:
            return True
        key = current_key(request)
        if key is not None:
            if key.organization.schema_name != schema:
                raise NotFound()
            return True
        membership = getattr(request.auth, "membership", None)
        if (
            not isinstance(membership, Membership)
            or membership.organization.schema_name != schema
        ):
            raise NotFound()
        return True


def current_key(request: Request) -> KeyAccess | None:
    """The API key the request is made with, if it is made with one."""
    access = request.auth
    return access if isinstance(access, KeyAccess) else None


def current_membership(request: Request) -> Membership:
    """The caller's membership in this organization, from request.auth (an
    accounts.authentication.Access). IsMember has already turned non-members away,
    so inside /t/<slug>/ there always is one. A key has none: the views that call
    this serve only what keys never do (orgs.policy.KEY_NEVER)."""
    if current_key(request) is not None:
        raise KeyNotAllowed
    membership = getattr(request.auth, "membership", None)
    assert isinstance(membership, Membership)
    return membership


def current_actor(request: Request) -> Actor:
    """The caller as orgs/policy.py sees them. A person's team roles are read when an
    action first needs them, once per Actor: a view builds one per request."""
    key = current_key(request)
    if key is not None:
        return Actor.of_key(key.key)
    return Actor.of(current_membership(request), current_factor(request))


def current_factor(request: Request) -> SecondFactor:
    """Where the caller's session stands with their second factor, as
    authentication read it (accounts.authentication.Access)."""
    factor = getattr(request.auth, "factor", None)
    assert isinstance(factor, SecondFactor)
    return factor


class _Allows(BasePermission):
    action: ClassVar[Action]

    def has_permission(self, request: Request, view: APIView) -> bool:
        require(current_actor(request), self.action)
        return True


class _RoleAllows(_Allows):
    def has_permission(self, request: Request, view: APIView) -> bool:
        require_role(current_actor(request), self.action)
        return True


@cache
def RoleAllows(action: Action) -> type[BasePermission]:
    """Allows(action) without the second factor: for a route whose service narrows
    the action from the body or the object, and requires the narrower one in full."""
    return type(f"RoleAllows({action})", (_RoleAllows,), {"action": action})


@cache
def Allows(action: Action) -> type[BasePermission]:
    """The permission class of an organization action, named like one since it is
    used as one: 403 role_not_allowed unless the caller's organization role allows
    it. After IsMember, where `sensitive(Allows(...))` and the defaults put it."""
    return type(f"Allows({action})", (_Allows,), {"action": action})
