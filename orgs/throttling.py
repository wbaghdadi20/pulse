"""The default throttle: a person's requests per address, as core.throttling counts
them; an API key's per key and per organization, never per address
(docs/adr/0016, 0039). Counted after authentication and permissions."""

from typing import TYPE_CHECKING

from rest_framework.request import Request

from core.errors import TooManyAttemptsError
from core.throttling import RateLimitThrottle

from .limits import LimitName, Limits, limits_of
from .permissions import current_key
from .policy import KEY_RULES, Actor

if TYPE_CHECKING:
    # As in core/throttling.py: rest_framework.views imports this module while loading.
    from rest_framework.views import APIView


class RequestThrottle(RateLimitThrottle):
    def allow_request(self, request: Request, view: APIView) -> bool:
        access = current_key(request)
        if access is None:
            return super().allow_request(request, view)
        organization = access.organization
        kind = Actor.of_key(access.key).key_kind
        assert kind is not None
        limits = limits_of(organization)
        # The organization's count only once the key's passes: a key over its own
        # limit costs its organization nothing. Ids repeat across organizations,
        # so the key's counter carries its organization's.
        self._count(
            f"apikey:{organization.pk}:{access.key.pk}",
            KEY_RULES[kind].rate_limit,
            limits,
        )
        self._count(
            f"org:{organization.pk}", "organization_requests_per_minute", limits
        )
        return True

    def _count(self, counter: str, name: LimitName, limits: Limits) -> None:
        decision = self.limiter(counter, getattr(limits, name))
        if not decision.allowed:
            raise TooManyAttemptsError(decision.retry_after, limit=name)
