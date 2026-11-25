"""HTTP layer only: parse and validate input, call a service, shape the response.

Domain errors raised by services (MonitorNotFound, MonitorNameTaken,
TimeoutNotBelowInterval) become 404 / 409 / 400 in core/exception_handler.py, so
there is no try/except here.
"""

import secrets
from typing import Any

from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.utils.cache import get_conditional_response, patch_vary_headers
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import AfterIdPagination, DefaultPagination
from core.views import PublicAPIView, get_only
from orgs import services as orgs
from orgs.permissions import current_membership
from orgs.tenancy import request_schema

from . import openapi, services, status_page
from .models import Monitor
from .serializers import IncidentSerializer, MonitorSerializer, UptimeQuerySerializer

# How often the live page asks. Most answers are a 304, so asking often is cheap.
LIVE_POLL_SECONDS = 5

# A listed origin's page may read the status and its ETag, and send If-None-Match.
CORS_ANSWER = {"Access-Control-Expose-Headers": "ETag"}
CORS_PREFLIGHT = {
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "If-None-Match",
    "Access-Control-Max-Age": "600",
}


def visible_monitor(request: Request, pk: int) -> Monitor:
    """The monitor with this id, if the caller's role lets them see it: 404 if there
    is none, or a member asks for one not assigned to them."""
    return services.get_monitor(pk, current_membership(request))


class MonitorListView(APIView):
    """/monitors/ : the monitors the caller may see."""

    @openapi.monitors_list
    def get(self, request: Request) -> Response:
        paginator: AfterIdPagination | DefaultPagination = (
            AfterIdPagination()
            if "after" in request.query_params
            else DefaultPagination()
        )
        monitors = services.list_monitors(current_membership(request))
        page = paginator.paginate_queryset(monitors, request, view=self)
        return paginator.get_paginated_response(MonitorSerializer(page, many=True).data)

    @openapi.monitors_create
    def post(self, request: Request) -> Response:
        serializer = MonitorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        monitor = services.create_monitor(
            current_membership(request), serializer.validated_data
        )
        return Response(MonitorSerializer(monitor).data, status=status.HTTP_201_CREATED)


class MonitorDetailView(APIView):
    """/monitors/<pk>/ : one monitor."""

    @openapi.monitors_retrieve
    def get(self, request: Request, pk: int) -> Response:
        return Response(MonitorSerializer(visible_monitor(request, pk)).data)

    @openapi.monitors_partial_update
    def patch(self, request: Request, pk: int) -> Response:
        monitor = visible_monitor(request, pk)  # 404 before validating the body
        serializer = MonitorSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        monitor = services.update_monitor(monitor, serializer.validated_data)
        return Response(MonitorSerializer(monitor).data)

    @openapi.monitors_destroy
    def delete(self, request: Request, pk: int) -> Response:
        services.delete_monitor(visible_monitor(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class MonitorCheckView(APIView):
    """/monitors/<pk>/check/ : run one check now."""

    @openapi.monitors_check
    def post(self, request: Request, pk: int) -> Response:
        # Always 200: a down target is a result, not an error in Pulse.
        return Response(services.check_monitor(visible_monitor(request, pk)))


class MonitorUptimeView(APIView):
    """/monitors/<pk>/uptime/?days=7|30|90"""

    @openapi.monitors_uptime
    def get(self, request: Request, pk: int) -> Response:
        monitor = visible_monitor(request, pk)
        query = UptimeQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(services.get_uptime(monitor, query.validated_data["days"]))


class MonitorIncidentListView(APIView):
    """/monitors/<pk>/incidents/ : open an incident by hand (e.g. planned outage)."""

    @openapi.monitors_incidents_create
    def post(self, request: Request, pk: int) -> Response:
        monitor = visible_monitor(request, pk)
        serializer = IncidentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        incident = services.open_incident_for(monitor, **serializer.validated_data)
        return Response(
            IncidentSerializer(incident).data, status=status.HTTP_201_CREATED
        )


class StatusPageView(PublicAPIView):
    """/status : public. 304 with no body when the caller's copy still holds. A page
    on one of the organization's status_origins may read it (CORS)."""

    @openapi.status_retrieve
    def get(self, request: Request) -> HttpResponseBase:
        page, etag = status_page.get_status_page()
        # Django's reading of If-None-Match: a list of tags, weak ones, and "*".
        response = get_conditional_response(request._request, etag=etag) or Response(
            page
        )
        response["ETag"] = etag
        # A copy may be kept, but has to be checked with Pulse before each use.
        response["Cache-Control"] = "no-cache"
        return with_cors(request, response, CORS_ANSWER)

    # The override DRF's own stub makes: its Request, not Django's HttpRequest.
    def options(self, request: Request, *args: Any, **kwargs: Any) -> Response:  # type: ignore[override]
        """A browser's preflight, before a request that sends If-None-Match."""
        return with_cors(
            request, Response(status=status.HTTP_204_NO_CONTENT), CORS_PREFLIGHT
        )

    def finalize_response(
        self, request: Request, response: Response, *args: Any, **kwargs: Any
    ) -> Response:
        # Every answer, errors too: whether a listed origin asked changes it, so
        # shared caches keep them apart.
        response = super().finalize_response(request, response, *args, **kwargs)
        patch_vary_headers(response, ["Origin"])
        return response


def with_cors[R: HttpResponseBase](
    request: Request, response: R, headers: dict[str, str]
) -> R:
    """CORS headers if the Origin is one the organization lists; never credentials.
    No Origin: nothing is read, so a cached page still costs no query."""
    origin = request.headers.get("Origin")
    schema = request_schema(request._request)
    if origin and schema is not None and orgs.allows_origin(schema, origin):
        response["Access-Control-Allow-Origin"] = origin
        for name, value in headers.items():
            response[name] = value
    return response


@get_only
def status_live(request: HttpRequest) -> HttpResponse:
    """/status/live : the status page for a browser. The HTML holds no data: its
    script asks /status every few seconds and redraws when the answer changes."""
    nonce = secrets.token_urlsafe(16)
    response = render(
        request,
        "monitors/status_live.html",
        {"nonce": nonce, "poll_seconds": LIVE_POLL_SECONDS},
    )
    # Only this page's own script and style run, and it may only call Pulse.
    response["Content-Security-Policy"] = (
        "default-src 'none'; connect-src 'self'; base-uri 'none'; "
        f"frame-ancestors 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'"
    )
    return response
