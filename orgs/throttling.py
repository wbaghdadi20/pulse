"""The default throttle: a person's requests per address, as core.throttling counts
them. An API key's are counted when the key is authenticated, per key and per
organization (apikeys.services.count_request; docs/adr/0016, 0039)."""

from typing import TYPE_CHECKING

from rest_framework.request import Request

from core.throttling import RateLimitThrottle

from .permissions import current_key

if TYPE_CHECKING:
    # As in core/throttling.py: rest_framework.views imports this module while loading.
    from rest_framework.views import APIView


class RequestThrottle(RateLimitThrottle):
    def allow_request(self, request: Request, view: APIView) -> bool:
        if current_key(request) is not None:
            return True
        return super().allow_request(request, view)
