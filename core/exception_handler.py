from typing import Any

from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from core.errors import (
    AuthenticationError,
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    LimitReached,
    NotFoundError,
    TooManyAttemptsError,
    UnavailableError,
)


class Conflict(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This conflicts with an existing resource."
    default_code = "conflict"


class Unavailable(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Try again shortly."
    default_code = "unavailable"

    def __init__(self, detail: str, wait: int) -> None:
        super().__init__(detail)
        self.wait = wait  # DRF turns it into Retry-After


def exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """Map domain errors to HTTP errors in one place, then let DRF build the response."""
    # Added to the body DRF builds: a value it would turn into a string.
    extra: dict[str, Any] = {}
    # An answer for this caller only, a login's challenge: never kept by a cache.
    private = False
    if isinstance(exc, LimitReached):
        extra = {"code": "limit_reached", "limit": exc.limit, "value": exc.value}
        exc = Conflict(str(exc))
    elif isinstance(exc, NotFoundError):
        exc = exceptions.NotFound(str(exc))
    elif isinstance(exc, ConflictError):
        if exc.code is not None:
            extra = {"code": exc.code, **exc.extra}
        exc = Conflict(str(exc))
    elif isinstance(exc, AuthenticationError):
        if exc.code is not None:
            extra = {"code": exc.code, **exc.answer}
        private = bool(exc.answer)
        exc = exceptions.AuthenticationFailed(str(exc))
        # DRF sets WWW-Authenticate only on its own 401s, before this handler runs.
        if "view" in context:
            view = context["view"]
            exc.auth_header = view.get_authenticate_header(view.request)  # type: ignore[attr-defined]
    elif isinstance(exc, ForbiddenError):
        exc = exceptions.PermissionDenied({"detail": str(exc), "code": exc.code})
    elif isinstance(exc, InvalidInputError):
        # The shape of a serializer's 400: {"<field>": ["<message>"]}.
        exc = exceptions.ValidationError({exc.field: exc.messages})
    elif isinstance(exc, TooManyAttemptsError):
        if exc.limit is not None:
            extra = {"limit": exc.limit}
        exc = exceptions.Throttled(wait=exc.retry_after)
    elif isinstance(exc, UnavailableError):
        exc = Unavailable(str(exc), wait=exc.retry_after)
    response = drf_exception_handler(exc, context)
    if response is not None:
        response.data.update(extra)
        if private:
            response["Cache-Control"] = "no-store"
    if response is not None and response.status_code == 404 and "view" in context:
        # DRF would add Allow from the view's methods: a non-member's 404 would then
        # differ from an unknown slug's, which has no view.
        context["view"].headers.pop("Allow", None)
    return response
