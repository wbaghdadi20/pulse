from dataclasses import dataclass

from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.request import Request

from accounts.authentication import KEYWORD
from core import logs
from core.throttling import client_address
from orgs.models import Organization
from orgs.tenancy import request_schema

from . import keys, services
from .errors import InvalidKey
from .models import ApiKey


@dataclass(frozen=True)
class KeyUser:
    """request.user for a request made with a key: no person."""

    key_id: int
    is_authenticated = True
    is_anonymous = False


@dataclass(frozen=True)
class KeyAccess:
    key: ApiKey
    organization: Organization


class APIKeyAuthentication(BaseAuthentication):
    """`Authorization: Bearer pulse_key_...` becomes request.user, a KeyUser, and
    request.auth, a KeyAccess, under /t/<slug>/ only. Any other Bearer token is the
    JWT class's. A key that is not usable answers as a bad token does. A usable key's
    request is counted here, before permissions, so a refused one counts too."""

    def authenticate(self, request: Request) -> tuple[KeyUser, KeyAccess] | None:
        parts = get_authorization_header(request).split()
        if (
            len(parts) < 2
            or parts[0].lower() != KEYWORD.lower().encode()
            or not parts[1].startswith(keys.PREFIX.encode())
        ):
            return None
        if len(parts) != 2 or request_schema(request._request) is None:
            raise InvalidKey
        try:
            value = parts[1].decode("ascii")
        except UnicodeError:
            raise InvalidKey from None
        if not keys.is_well_formed(value):
            raise InvalidKey
        key, organization = services.usable_key(value, client_address(request))
        logs.api_key.set(logs.LoggedKey(id=key.pk, prefix=key.prefix))
        services.count_request(key, organization)
        return KeyUser(key.pk), KeyAccess(key, organization)

    def authenticate_header(self, request: Request) -> str:
        # DRF answers 401 with the first class's header; without one, 403.
        return KEYWORD
