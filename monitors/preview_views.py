from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from orgs.permissions import current_actor

from . import preview, preview_openapi, services
from .models import Severity
from .preview_serializers import RoutingPreviewSerializer


class MonitorRoutingView(APIView):
    """/monitors/<pk>/routing/ : who would be told if an incident opened now."""

    @preview_openapi.monitors_routing
    def get(self, request: Request, pk: int) -> Response:
        actor = current_actor(request)
        monitor = services.get_monitor(pk, actor)
        return Response(
            RoutingPreviewSerializer(
                {
                    "severity": Severity(monitor.severity).label,
                    # get_monitor() read them with it.
                    "open_incidents": len(getattr(monitor, "open_incident_kinds", [])),
                    "kinds": preview.who_is_told(monitor, actor),
                }
            ).data
        )
