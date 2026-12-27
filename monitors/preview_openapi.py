"""The OpenAPI description of /t/<slug>/monitors/<id>/routing/."""

from typing import Any

from drf_spectacular.utils import OpenApiExample, extend_schema

from .openapi import MONITOR_ERRORS, MONITOR_PARAMETERS
from .preview_serializers import RoutingPreviewSerializer

ON_CALL: dict[str, Any] = {
    "id": 2,
    "name": "On-call",
    "type": "webhook",
    "layer": "organization",
    "route_id": 7,
    "fallback": False,
    "health": {
        "state": "working",
        "since": "2026-12-14T03:12:01Z",
        "observed_at": "2026-12-20T08:30:00Z",
        "reason": None,
    },
}
BACKUP = {**ON_CALL, "id": 5, "name": "Managers", "route_id": 9, "fallback": True}


def _answer(severity: str, *kinds: dict[str, Any]) -> dict[str, Any]:
    return {"severity": severity, "open_incidents": 0, "kinds": list(kinds)}


def _kind(incident_kind: str, **values: Any) -> dict[str, Any]:
    return {
        "incident_kind": incident_kind,
        "coverage": "primary",
        "reason": None,
        "destinations": [ON_CALL],
        "standby": [],
        "personal_not_shown": 0,
    } | values


IN_PLACE = {
    "coverage": "fallback",
    "reason": "destination_not_usable",
    "destinations": [BACKUP],
}
NOBODY = {"coverage": "none", "reason": "no_matching_route", "destinations": []}

monitors_routing = extend_schema(
    operation_id="monitors_routing_retrieve",
    summary="Who a monitor's alerts would reach",
    description=(
        "Who would be told if an incident of the monitor opened now, for each kind of "
        "incident, and by which route: decided as for a real one. It is about the next "
        "incident. One open already (`open_incidents`) keeps its severity and the "
        "destinations chosen when it opened, and its ending goes to those told it "
        "opened (`/t/<slug>/monitors/<id>/alerts/`); in a maintenance window none "
        "opens. `latency` is answered for a monitor whose `latency_threshold` is null "
        "too, though none opens until it has one. Every member and key that reads the "
        "monitor reads this. Destinations are named, never where they point; "
        "somebody's own are named to them, the owner and admins, and only counted for "
        "everybody else (`personal_not_shown`)."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    responses={200: RoutingPreviewSerializer, **MONITOR_ERRORS},
    examples=[
        OpenApiExample(
            "On-call and the contact's own destination, with a backup",
            response_only=True,
            status_codes=[200],
            value=_answer(
                "critical",
                _kind("availability", standby=[BACKUP], personal_not_shown=1),
                _kind("latency", standby=[BACKUP], personal_not_shown=1),
            ),
        ),
        OpenApiExample(
            "On-call is switched off: its backup",
            response_only=True,
            status_codes=[200],
            value=_answer(
                "critical",
                _kind("availability", **IN_PLACE),
                _kind("latency", **IN_PLACE),
            ),
        ),
        OpenApiExample(
            "Nobody",
            response_only=True,
            status_codes=[200],
            value=_answer(
                "warning", _kind("availability", **NOBODY), _kind("latency", **NOBODY)
            ),
        ),
    ],
)
