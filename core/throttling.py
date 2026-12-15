"""Rate limits as DRF throttles: DRF calls them on every request and turns a refusal
into 429 with a Retry-After header. The counting itself is in core/ratelimit.py."""

from typing import TYPE_CHECKING

from django.conf import settings
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle

from .ratelimit import Limiter, fail_closed, fixed_window

if TYPE_CHECKING:
    # rest_framework.views imports this module (DEFAULT_THROTTLE_CLASSES) while it
    # is still loading, so it cannot be imported back at runtime.
    from rest_framework.views import APIView


class RateLimitThrottle(BaseThrottle):
    """PULSE_RATE_LIMIT_PER_MINUTE requests a minute for each client address."""

    scope = "api"
    limit_setting = "PULSE_RATE_LIMIT_PER_MINUTE"
    # The strategy. staticmethod: a plain function here would be bound as a method.
    limiter: Limiter = staticmethod(fixed_window)

    def allow_request(self, request: Request, view: APIView) -> bool:
        # get_ident is DRF's: the connection's address, or the one a trusted proxy
        # reported when NUM_PROXIES says there is one.
        client = f"{self.scope}:{self.get_ident(request)}"
        decision = self.limiter(client, getattr(settings, self.limit_setting))
        self.retry_after = decision.retry_after
        return decision.allowed

    def wait(self) -> float:
        return self.retry_after


class AuthRateThrottle(RateLimitThrottle):
    """The stricter limit on /login, /reauth and /signup: each request there costs a
    password hash, and passwords are guessed there. Counted apart from the rest."""

    scope = "auth"
    limit_setting = "PULSE_AUTH_RATE_LIMIT_PER_MINUTE"


class PasswordResetThrottle(AuthRateThrottle):
    """/password-reset/confirm: each valid link costs a password hash. Counted apart
    from logins, and refused with 503 when it cannot be counted."""

    scope = "reset"

    def allow_request(self, request: Request, view: APIView) -> bool:
        with fail_closed():
            return super().allow_request(request, view)


class MfaCodeThrottle(AuthRateThrottle):
    """Routes that check a second factor's code: counted apart from logins, and
    refused with 503 when it cannot be counted."""

    scope = "mfa"

    def allow_request(self, request: Request, view: APIView) -> bool:
        with fail_closed():
            return super().allow_request(request, view)


def client_address(request: Request) -> str:
    return BaseThrottle().get_ident(request)
