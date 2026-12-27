"""The OpenAPI description of /t/<slug>/routes/."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema

from core import openapi
from orgs.limits import Limits
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .errors import RouteLostItsTarget
from .route_serializers import (
    RoutePageSerializer,
    RouteSerializer,
    RouteWriteSerializer,
)

TAGS = ["routes"]
MOST = Limits().max_organization_routes
FOR_OWNER_AND_ADMINS = (
    "For the owner and admins; the role is checked before any lookup or body. "
    f"{openapi.KEY_REFUSED_TEXT}"
)
ROLE_OR_KEY = openapi.key_refused("`role_not_allowed`: for the owner and admins.")
ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The route's `id`, from `GET /t/<slug>/routes/`.",
    examples=[OpenApiExample("12", value=12)],
)
AFTER = OpenApiParameter(
    "after",
    {"type": "integer", "minimum": 0},
    description="The page after this route id: `0`, or none, for the first.",
)
NOT_FOUND = openapi.error(
    f"{SAME_404} Or no route of this organization has this id.",
    no_organization="Not found.",
    no_route="Route 12 not found.",
)
REFUSED_NAMES = {
    "unknown_destination": {
        "destination_id": ["No destination of this organization has this id."]
    },
    "unknown_monitor": {"monitor_id": ["No monitor of this organization has this id."]},
    "unknown_team": {"team_id": ["No team of this organization has this id."]},
    "not_a_member": {
        "contact_id": ["Membership 99 is not an active member of this organization."]
    },
    "unknown_tag": {"tag_ids": ["No tag of this organization has one of these ids."]},
    "unknown_severity": {"min_severity": ['"fatal" is not a valid choice.']},
}

EVERYTHING = {
    "id": 12,
    "layer": "organization",
    "destination": {"id": 6, "name": "general", "usable": True},
    "monitor_id": None,
    "team_id": None,
    "contact_id": None,
    "tag_ids": [],
    "incident_kind": None,
    "min_severity": "info",
    "enabled": True,
    "disabled_reason": None,
    "is_default": True,
    "created_at": "2027-01-11T09:00:00Z",
}
ON_CALL = {
    **EVERYTHING,
    "id": 13,
    "destination": {"id": 7, "name": "On-call", "usable": True},
    "min_severity": "critical",
    "is_default": False,
}
ERP = {
    **EVERYTHING,
    "id": 15,
    "destination": {"id": 8, "name": "ERP on-call", "usable": True},
    "team_id": 3,
    "min_severity": "critical",
    "is_default": False,
}
PAYMENTS = {**ON_CALL, "id": 16, "tag_ids": [4], "min_severity": "info"}
PURGED = {
    **EVERYTHING,
    "id": 14,
    "enabled": False,
    "disabled_reason": "target_purged",
    "is_default": False,
}

routes_list = extend_schema(
    operation_id="routes_list",
    summary="List the routes",
    description=(
        "Which alerts go to which destination, oldest route first. When an incident "
        "opens, each enabled route whose filters all match it sends it to its "
        "destination, if that one is active; a destination several routes match is "
        "told once. How the incident ended goes to whoever was told it opened, "
        "whatever the routes say by then. Pages: `?after=<last id>&limit=`; follow "
        f"`next` until it is null. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, AFTER, openapi.limit_parameter("Routes")],
    responses={
        200: RoutePageSerializer,
        400: openapi.field_errors(
            "`after` is not a number of 0 or more.",
            bad_after={
                "after": ["Must be the id of the last row seen, or 0 to start."]
            },
        ),
        403: ROLE_OR_KEY,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Everything to one, the critical to another, one switched off by a purge, "
            "and one team's critical",
            response_only=True,
            value={"next": None, "results": [EVERYTHING, ON_CALL, PURGED, ERP]},
        )
    ],
)

routes_create = extend_schema(
    operation_id="routes_create",
    summary="Add a route",
    description=(
        "Sends the alerts that match all the filters given to one destination; with "
        "no filter, every alert. It applies to the incidents that open from then on. "
        f"An organization has at most {MOST} routes by default. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=TENANT_PARAMETERS,
    request=RouteWriteSerializer,
    responses={
        201: RouteSerializer,
        400: openapi.field_errors(
            "`destination_id` is missing, or no live destination of this "
            "organization has it; no live monitor has `monitor_id`; no team has "
            "`team_id`; `contact_id` is no active member's; no tag has one of "
            "`tag_ids`; or a value is not one of its field's.",
            **REFUSED_NAMES,
        ),
        403: ROLE_OR_KEY,
        409: openapi.limit_reached(
            "The organization has as many routes as it may: delete one first.",
            "max_organization_routes",
            MOST,
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample("everything", request_only=True, value={"destination_id": 6}),
        OpenApiExample(
            "critical only",
            request_only=True,
            value={"destination_id": 7, "min_severity": "critical"},
        ),
        OpenApiExample(
            "one team's critical alerts",
            request_only=True,
            value={"destination_id": 8, "team_id": 3, "min_severity": "critical"},
        ),
        OpenApiExample(
            "one monitor, when it is down",
            request_only=True,
            value={
                "destination_id": 7,
                "monitor_id": 5,
                "incident_kind": "availability",
            },
        ),
        OpenApiExample(
            "the monitors with a tag",
            request_only=True,
            value={"destination_id": 7, "tag_ids": [4]},
        ),
        OpenApiExample(
            "critical only", response_only=True, status_codes=[201], value=ON_CALL
        ),
        OpenApiExample(
            "the monitors with a tag",
            response_only=True,
            status_codes=[201],
            value=PAYMENTS,
        ),
    ],
)

routes_retrieve = extend_schema(
    operation_id="routes_retrieve",
    summary="Read a route",
    description=f"One of the organization's routes. {FOR_OWNER_AND_ADMINS}",
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    responses={
        200: RouteSerializer,
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[OpenApiExample("critical only", response_only=True, value=ON_CALL)],
)

routes_update = extend_schema(
    operation_id="routes_partial_update",
    summary="Change a route",
    description=(
        "Changes the fields sent, the others stay. It applies to the incidents that "
        "open from then on. A route Pulse switched off because the monitor it named "
        "was purged (`disabled_reason` `target_purged`) is enabled only with "
        "`monitor_id` in the same request, null for every monitor: enabled as it is, "
        "it would send every monitor's alerts there. Nothing refuses to change or "
        "delete the last route without filters; `GET /t/<slug>/` then warns. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    request=RouteWriteSerializer,
    responses={
        200: RouteSerializer,
        400: openapi.field_errors(
            "As on create; or a route switched off by a purge was enabled without "
            "saying what it is for.",
            **REFUSED_NAMES,
            lost_its_target={"monitor_id": [str(RouteLostItsTarget())]},
        ),
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[
        OpenApiExample("switch it off", request_only=True, value={"enabled": False}),
        OpenApiExample(
            "enable one a purge switched off, for another monitor",
            request_only=True,
            value={"enabled": True, "monitor_id": 5},
        ),
        OpenApiExample(
            "critical only", response_only=True, status_codes=[200], value=ON_CALL
        ),
    ],
)

routes_destroy = extend_schema(
    operation_id="routes_destroy",
    summary="Delete a route",
    description=(
        "Its destination stays, and gets only what its other routes send. Alerts "
        f"already being sent are not stopped. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    responses={
        204: None,
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
)
