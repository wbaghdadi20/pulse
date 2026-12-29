"""Marking part of the API deprecated (docs/adr/0041). A deprecated operation is
flagged in the schema, its answers carry Deprecation (RFC 9745), a Link to the
notice and, once its removal is decided, Sunset (RFC 8594); each use of it, or of
a deprecated request parameter, is logged so that removal is decided from use."""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import wraps
from typing import Any

from django.http import HttpRequest
from django.utils.http import http_date
from drf_spectacular.utils import extend_schema
from rest_framework.request import Request

# The least notice a sunset gives, at any version (README, API, Compatibility); one
# release must ship in between as well, which review checks.
MIN_NOTICE = timedelta(days=90)
ATTRIBUTE = "pulse_deprecation"
# Each organization's URLs are built under its own slug: one route for all of them.
TENANT_PREFIX = re.compile(r"^t/[^/]+/")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Deprecation:
    since: date
    link: str
    sunset: date | None = None

    def __post_init__(self) -> None:
        if self.sunset is not None and self.sunset < self.since + MIN_NOTICE:
            raise ValueError(
                f"sunset {self.sunset} is less than {MIN_NOTICE.days} days after "
                f"{self.since}: a sunset gives clients at least that much notice"
            )

    def headers(self) -> dict[str, str]:
        headers = {
            # A Structured Field Date (RFC 9651 3.3.7): @ and the Unix seconds.
            "Deprecation": f"@{_midnight(self.since)}",
            "Link": f'<{self.link}>; rel="deprecation"',
        }
        if self.sunset is not None:
            headers["Sunset"] = http_date(_midnight(self.sunset))
        return headers


def deprecated[F: Callable[..., Any]](
    *, since: date, link: str, sunset: date | None = None
) -> Callable[[F], F]:
    """For an APIView's method, above or below its own extend_schema."""
    notice = Deprecation(since, link, sunset)
    extensions = {"x-sunset": sunset.isoformat()} if sunset is not None else None
    schema = extend_schema(deprecated=True, extensions=extensions)

    def mark(method: F) -> F:
        marked = schema(method)
        setattr(marked, ATTRIBUTE, notice)
        return marked

    return mark


def deprecated_parameters[F: Callable[..., Any]](*names: str) -> Callable[[F], F]:
    """For an APIView's method: logs each of these query or body parameters a request
    sends. The schema marks them itself (OpenApiParameter(deprecated=True), or
    extend_schema_serializer(deprecate_fields=[...]) on the serializer)."""

    def mark(method: F) -> F:
        @wraps(method)
        def logging_use(self: Any, request: Request, *args: Any, **kwargs: Any) -> Any:
            try:
                return method(self, request, *args, **kwargs)
            finally:
                for name in names:
                    if name in request.query_params or name in _parsed_body(request):
                        used(request._request, parameter=name)

        return logging_use  # type: ignore[return-value]

    return mark


def used(request: HttpRequest, *, parameter: str | None = None) -> None:
    """One line per use. The organization, and an API key's id and prefix, are on
    every line of a request already (core.logs.ContextFilter)."""
    match = request.resolver_match
    membership = getattr(getattr(request, "auth", None), "membership", None)
    log.info(
        "deprecated parameter used" if parameter else "deprecated operation used",
        extra={
            "route": TENANT_PREFIX.sub(
                "t/<slug>/", match.route if match else request.path
            ),
            "method": request.method,
            "membership_id": getattr(membership, "pk", None),
            **({"parameter": parameter} if parameter else {}),
        },
    )


def _parsed_body(request: Request) -> Mapping[str, Any]:
    """The body as the view parsed it, never parsed here: parsing first would answer
    a bad body's 400 before the view's own 404 (ADR 0036)."""
    data = getattr(request, "_full_data", None)
    return data if isinstance(data, Mapping) else {}


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
