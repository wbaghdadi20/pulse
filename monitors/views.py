"""HTTP layer only: parse and validate input, call a service, shape the response.

Domain errors raised by services (MonitorNotFound, RoleNotAllowed, MonitorNameTaken,
TimeoutNotBelowInterval, DegradedNotBelowTimeout) become 404 / 403 / 409 / 400 in
core/exception_handler.py,
so there is no try/except here. The services check the caller's role; a view only
hands them the caller (orgs.permissions.current_actor).
"""

import secrets
from collections.abc import Callable
from functools import partial, wraps
from typing import Any

from django.http import Http404, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.utils import timezone
from django.utils.cache import get_conditional_response
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import (
    AfterIdPagination,
    BeforeIdPagination,
    DefaultPagination,
    IdsFirstPagination,
    ReportPagination,
)
from core.views import PublicAPIView, get_only
from orgs.permissions import current_actor

from . import openapi, services, status_page
from .serializers import (
    PER_DAY,
    AlertSerializer,
    BreakdownQuerySerializer,
    DeletedMonitorSerializer,
    IncidentDetailSerializer,
    IncidentListQuerySerializer,
    IncidentSerializer,
    MonitorContactSerializer,
    MonitorCreateSerializer,
    MonitorListQuerySerializer,
    MonitorSerializer,
    MonitorTeamSerializer,
    ReliabilityQuerySerializer,
    UptimeQuerySerializer,
)
from .unobserved import unobserved_ms

# How often the live page asks. Most answers are a 304, so asking often is cheap.
LIVE_POLL_SECONDS = 5

# Any website's page may read the status API and its ETag: the data is public, and
# no credentials are allowed (docs/adr/0027-cors-for-the-status-api.md).
CORS_ANSWER = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Expose-Headers": "ETag",
}
# What a script may send after the preflight: If-None-Match, for the 304s.
CORS_PREFLIGHT = {
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "If-None-Match",
    "Access-Control-Max-Age": "600",
}


class MonitorListView(APIView):
    """/monitors/ : every monitor of the organization."""

    @openapi.monitors_list
    def get(self, request: Request) -> Response:
        # From a QueryDict, DRF reads an empty value as none: `?team=` would list all.
        query = MonitorListQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        paginator: AfterIdPagination | DefaultPagination = (
            AfterIdPagination()
            if "after" in request.query_params
            else DefaultPagination()
        )
        monitors = services.list_monitors(
            current_actor(request),
            query.validated_data.get("team"),
            query.validated_data.get("in_maintenance"),
            query.validated_data.get("contact"),
        )
        page = paginator.paginate_queryset(monitors, request, view=self)
        return paginator.get_paginated_response(
            MonitorSerializer(page, many=True, context={"request": request}).data
        )

    @openapi.monitors_create
    def post(self, request: Request) -> Response:
        actor = current_actor(request)
        serializer = MonitorCreateSerializer(
            data=request.data, context={"actor": actor}
        )
        serializer.is_valid(raise_exception=True)
        monitor = services.create_monitor(actor, serializer.validated_data)
        return Response(
            MonitorSerializer(monitor, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class MonitorDetailView(APIView):
    """/monitors/<pk>/ : one monitor."""

    @openapi.monitors_retrieve
    def get(self, request: Request, pk: int) -> Response:
        monitor = services.get_monitor(pk, current_actor(request))
        return Response(MonitorSerializer(monitor, context={"request": request}).data)

    @openapi.monitors_partial_update
    def patch(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)  # 404 before validating the body
        serializer = MonitorSerializer(
            data=request.data, partial=True, context={"actor": actor}
        )
        serializer.is_valid(raise_exception=True)  # 400 before the role's 403
        monitor = services.update_monitor(actor, monitor, serializer.validated_data)
        return Response(MonitorSerializer(monitor, context={"request": request}).data)

    @openapi.monitors_destroy
    def delete(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        services.delete_monitor(actor, services.get_monitor(pk, actor))
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeletedMonitorListView(APIView):
    """/monitors/deleted/ : the deleted monitors that can still be restored."""

    @openapi.monitors_deleted_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        monitors = services.list_deleted_monitors(current_actor(request))
        page = paginator.paginate_queryset(monitors, request, view=self)
        return paginator.get_paginated_response(
            DeletedMonitorSerializer(page, many=True, context={"request": request}).data
        )


class MonitorRestoreView(APIView):
    """/monitors/<pk>/restore/ : a deleted monitor live again. A body is ignored."""

    @openapi.monitors_restore
    def post(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        services.restore_monitor(actor, pk)
        monitor = services.get_monitor(pk, actor)
        return Response(MonitorSerializer(monitor, context={"request": request}).data)


class MonitorTeamView(APIView):
    """/monitors/<pk>/team/ : moving a monitor to a team, or to organization level."""

    @openapi.monitors_team_update
    def put(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)  # 404 before validating the body
        serializer = MonitorTeamSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)  # 400 before the role's 403
        monitor = services.move_monitor(
            actor, monitor, serializer.validated_data["team_id"]
        )
        return Response(MonitorSerializer(monitor, context={"request": request}).data)


class MonitorContactView(APIView):
    """/monitors/<pk>/contact/ : setting the contact, clearing it, stepping down."""

    @openapi.monitors_contact_update
    def put(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)  # 404 before validating the body
        serializer = MonitorContactSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)  # 400 before the role's 403
        services.set_contact(actor, monitor, **serializer.validated_data)
        return Response(
            MonitorSerializer(
                services.get_monitor(pk, actor), context={"request": request}
            ).data
        )

    @openapi.monitors_contact_destroy
    def delete(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        services.clear_contact(actor, services.get_monitor(pk, actor))
        return Response(status=status.HTTP_204_NO_CONTENT)


class MonitorCheckView(APIView):
    """/monitors/<pk>/check/ : probe the URL now and answer; nothing is recorded."""

    @openapi.monitors_check
    def post(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)
        # 200 for any result: a down target is a result, not an error in Pulse.
        return Response(services.check_monitor_now(actor, monitor))


class MonitorUptimeView(APIView):
    """/monitors/<pk>/uptime/?days=7|30|90"""

    @openapi.monitors_uptime
    def get(self, request: Request, pk: int) -> Response:
        monitor = services.get_monitor(pk, current_actor(request))
        query = UptimeQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(services.get_uptime(monitor, query.validated_data["days"]))


class MonitorBreakdownView(APIView):
    """/monitors/<pk>/breakdown/?days=7|30|90&per=day"""

    @openapi.monitors_breakdown
    def get(self, request: Request, pk: int) -> Response:
        monitor = services.get_monitor(pk, current_actor(request))
        query = BreakdownQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            services.get_breakdown(
                monitor,
                query.validated_data["days"],
                per_day=query.validated_data.get("per") == PER_DAY,
            )
        )


def _reliability_query(request: Request) -> dict[str, Any]:
    # From a QueryDict, DRF reads an empty value as none.
    query = ReliabilityQuerySerializer(data=request.query_params.dict())
    query.is_valid(raise_exception=True)
    asked: dict[str, Any] = query.validated_data
    return asked


class ReliabilityView(APIView):
    """/reliability/?days=7|30|90 or ?month=YYYY-MM, and ?team=<id>|none"""

    @openapi.reliability_report
    def get(self, request: Request) -> Response:
        return Response(services.get_reliability(**_reliability_query(request)))


class ReliabilityTeamListView(APIView):
    """/reliability/teams/ : the report's teams, with the same query and in pages."""

    @openapi.reliability_teams
    def get(self, request: Request) -> Response:
        asked = _reliability_query(request)
        paginator = ReportPagination()
        page = paginator.paginate_read(
            partial(services.reliability_of_teams, **asked), request
        )
        return paginator.get_paginated_response(page)


class ReliabilityMonitorListView(APIView):
    """/reliability/monitors/ : the report's monitors, with the same query and in
    pages."""

    @openapi.reliability_monitors
    def get(self, request: Request) -> Response:
        asked = _reliability_query(request)
        paginator = ReportPagination()
        page = paginator.paginate_read(
            partial(services.reliability_of_monitors, **asked), request
        )
        return paginator.get_paginated_response(page)


class MonitorIncidentListView(APIView):
    """/monitors/<pk>/incidents/ : its incidents, newest first; open one by hand
    (e.g. planned outage)."""

    @openapi.monitors_incidents_list
    def get(self, request: Request, pk: int) -> Response:
        monitor = services.get_monitor(pk, current_actor(request))
        # From a QueryDict, DRF reads an empty value as none.
        query = IncidentListQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        paginator = IdsFirstPagination()
        page = paginator.paginate_queryset(
            services.incidents_of(monitor, only_open="open" in query.validated_data),
            request,
            view=self,
        )
        return paginator.get_paginated_response(
            IncidentSerializer(page, many=True).data
        )

    @openapi.monitors_incidents_create
    def post(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)
        serializer = IncidentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        incident = services.open_incident_by_hand(
            actor, monitor, **serializer.validated_data
        )
        return Response(
            IncidentSerializer(incident).data, status=status.HTTP_201_CREATED
        )


class MonitorIncidentDetailView(APIView):
    """/monitors/<pk>/incidents/<incident_id>/ : one, with what its alerts came to."""

    @openapi.monitors_incidents_retrieve
    def get(self, request: Request, pk: int, incident_id: int) -> Response:
        monitor = services.get_monitor(pk, current_actor(request))
        incident = services.get_incident(monitor, incident_id)
        unobserved = unobserved_ms(incident, timezone.now())
        return Response(
            IncidentDetailSerializer(
                incident, context={"unobserved_ms": unobserved}
            ).data
        )


class MonitorAlertListView(APIView):
    """/monitors/<pk>/alerts/ : its alerts, newest first, and what became of each."""

    @openapi.monitors_alerts
    def get(self, request: Request, pk: int) -> Response:
        paginator = BeforeIdPagination()
        page = paginator.paginate_queryset(
            services.alerts_of(pk, current_actor(request)), request, view=self
        )
        return paginator.get_paginated_response(AlertSerializer(page, many=True).data)


class StatusPageView(PublicAPIView):
    """/status : public. 304 with no body when the caller's copy still holds. A page
    on any website may read it (CORS)."""

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        # Before the method is looked up: a deleted organization's 405 would say it
        # exists.
        self.cached = status_page.served_page()

    @openapi.status_retrieve
    def get(self, request: Request) -> HttpResponseBase:
        page, etag = status_page.get_status_page(self.cached)
        # Django's reading of If-None-Match: a list of tags, weak ones, and "*".
        response = get_conditional_response(request._request, etag=etag) or Response(
            page
        )
        response["ETag"] = etag
        # A copy may be kept, but has to be checked with Pulse before each use.
        response["Cache-Control"] = "no-cache"
        return response

    # DRF's Request where Django's View takes an HttpRequest; DRF's stub does the same.
    def options(self, request: Request, *args: Any, **kwargs: Any) -> Response:  # type: ignore[override]
        """A browser's preflight, before a request that sends If-None-Match."""
        return Response(status=status.HTTP_204_NO_CONTENT, headers=CORS_PREFLIGHT)

    def finalize_response(
        self, request: Request, response: Response, *args: Any, **kwargs: Any
    ) -> Response:
        # Every answer of the view, whatever the Origin, so none can miss them; not a
        # deleted organization's 404, which is an unknown slug's.
        response = super().finalize_response(request, response, *args, **kwargs)
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return response
        for name, value in CORS_ANSWER.items():
            response[name] = value
        return response


def served_only(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Outside DRF, before the method is judged: a deleted organization answers as
    an unknown slug (docs/adr/0061)."""

    @wraps(view)
    def served(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not status_page.is_served():
            raise Http404
        return view(request, *args, **kwargs)

    return served


@served_only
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
