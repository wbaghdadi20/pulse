"""Gives every request an id, and logs one line when the request has been answered.
Marks the answers of a deprecated operation (docs/adr/0041)."""

import logging
import re
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from django.core.signals import request_finished
from django.http import HttpRequest, HttpResponse

from . import deprecation
from .deprecation import ATTRIBUTE, Deprecation
from .logs import api_key, organization, request_id, shortened

log = logging.getLogger(__name__)

HEADER = "X-Request-ID"
# What a caller may send as its own id. The value goes into every log line and
# back out in a response header, so anything else is replaced, not cleaned up.
ACCEPTABLE = re.compile(r"[A-Za-z0-9._-]{1,64}")

# True from the start of a request until it has finished: core.mail never sends then.
serving_request: ContextVar[bool] = ContextVar("serving_request", default=False)


def id_for(sent: str | None) -> str:
    """The caller's id if it sent an acceptable one, otherwise a new uuid4."""
    if sent is not None and ACCEPTABLE.fullmatch(sent):
        return sent
    return str(uuid.uuid4())


class RequestIDMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        current = id_for(request.headers.get(HEADER))
        request_id.set(current)
        serving_request.set(True)
        started = time.perf_counter()
        response = self.get_response(request)
        response[HEADER] = current
        # The path without its query string, and nothing from the headers or the
        # body: those are where tokens and passwords travel.
        log.info(
            "request finished",
            extra={
                "method": request.method,
                "path": shortened(request.path),
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            },
        )
        return response


def forget_request_id(**kwargs: Any) -> None:
    """This process serves the next request too. Not done when the middleware
    returns: Django logs its own line for a 4xx or 5xx after that. The
    organization, the API key and the request's ban on mail go with it."""
    request_id.set(None)
    organization.set(None)
    api_key.set(None)
    serving_request.set(False)


request_finished.connect(forget_request_id)


class DeprecationMiddleware:
    """Logs each use of a deprecated operation by an authenticated caller, and adds
    its headers to its answers below 400. Never to an error: a non-member's 404 must
    stay an unknown slug's, headers included."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        notice = deprecation_of(request)
        # DRF sets the Django request's user when it authenticates the caller.
        user = getattr(request, "user", None)
        if notice is not None and user is not None and user.is_authenticated:
            deprecation.used(request)
        if notice is not None and response.status_code < 400:
            for name, value in notice.headers().items():
                if name == "Link" and name in response:
                    value = f"{response[name]}, {value}"
                response[name] = value
        return response


def deprecation_of(request: HttpRequest) -> Deprecation | None:
    match = request.resolver_match
    view_class = getattr(match.func, "view_class", None) if match else None
    method = (request.method or "").lower()
    if method == "head" and not hasattr(view_class, "head"):
        # Django's View answers HEAD with get when the view has no head.
        method = "get"
    notice = getattr(getattr(view_class, method, None), ATTRIBUTE, None)
    return notice if isinstance(notice, Deprecation) else None
