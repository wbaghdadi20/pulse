"""The OpenAPI description of /t/<slug>/teams/..."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)

from core import openapi
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import TeamDetailSerializer, TeamPageSerializer, TeamWriteSerializer

TEAM_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The team's id.",
    examples=[OpenApiExample("3", value=3)],
)
TEAM_NOT_FOUND = openapi.error(
    f"{SAME_404} Or no such team.",
    no_organization="Not found.",
    no_team="Team 3 not found.",
)

TEAM_ERRORS = {**openapi.TOKEN_ERRORS, 404: TEAM_NOT_FOUND}
NAME_ERRORS = {
    "blank": {"name": ["This field may not be blank."]},
    "too_long": {"name": ["Ensure this field has no more than 100 characters."]},
}
NAME_TAKEN = openapi.error(
    "Another team of the organization has this name, ignoring case.",
    name_taken='A team named "ERP" exists.',
)


LEAD = {"id": 13, "email": "lead@acme.example"}
ERP = {
    "id": 3,
    "name": "ERP",
    "members": 2,
    "leads": [LEAD],
    "created_at": "2026-12-01T09:00:00Z",
}
ERP_ROSTER = [
    {
        "id": 14,
        "email": "dev@acme.example",
        "role": "member",
        "added_at": "2026-12-01T09:05:00Z",
    },
    {**LEAD, "role": "lead", "added_at": "2026-12-01T09:01:00Z"},
]

teams_list = extend_schema(
    operation_id="teams_list",
    summary="List the teams",
    description=(
        "Every team of this organization, by name, with how many people are in "
        "each and its leads. Every member may read them."
    ),
    tags=["teams"],
    parameters=[
        *TENANT_PARAMETERS,
        openapi.limit_parameter("Teams"),
        openapi.offset_parameter("by name"),
    ],
    responses={200: TeamPageSerializer, **TENANT_ERRORS},
    examples=[
        OpenApiExample(
            "ERP",
            response_only=True,
            value={"count": 1, "next": None, "previous": None, "results": [ERP]},
        ),
    ],
)

teams_retrieve = extend_schema(
    operation_id="teams_retrieve",
    summary="Get a team",
    description=(
        "One team of this organization, and everyone in it with their role: "
        "`lead` or `member`. Every member may read it."
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    responses={200: TeamDetailSerializer, **TEAM_ERRORS},
    examples=[
        OpenApiExample(
            "ERP",
            response_only=True,
            value={**ERP, "roster": ERP_ROSTER},
        ),
    ],
)

NEW_TEAM = {
    "id": 4,
    "name": "Payroll",
    "members": 0,
    "leads": [],
    "created_at": "2026-12-03T09:00:00Z",
    "roster": [],
}

teams_create = extend_schema(
    operation_id="teams_create",
    summary="Create a team",
    description=(
        "A team of this organization, with nobody in it and no monitor. Its name "
        "is unique in the organization, ignoring case, and spaces before and after "
        "it are dropped. Who may: an admin or the owner. Then move monitors into it "
        "with `PUT /t/<slug>/monitors/<id>/team/`."
    ),
    tags=["teams"],
    parameters=TENANT_PARAMETERS,
    request=TeamWriteSerializer,
    responses={
        201: TeamDetailSerializer,
        400: openapi.field_errors(
            "`name` is missing, blank, or longer than 100 characters.",
            missing={"name": ["This field is required."]},
            **NAME_ERRORS,
        ),
        403: openapi.role_refused(
            "Only an admin or the owner creates teams. The body is checked first: an "
            "invalid one is a 400."
        ),
        409: NAME_TAKEN,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample("Payroll", request_only=True, value={"name": "Payroll"}),
        OpenApiExample("Payroll", response_only=True, value=NEW_TEAM),
    ],
)

teams_partial_update = extend_schema(
    operation_id="teams_partial_update",
    summary="Rename a team",
    description=(
        "Changes the fields sent, the others stay: today its `name`, unique in the "
        "organization, ignoring case. Who may: the team's lead, an admin or the "
        "owner. Its monitors and people stay as they are."
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    request=TeamWriteSerializer,
    responses={
        200: TeamDetailSerializer,
        400: openapi.field_errors("`name` is blank or too long.", **NAME_ERRORS),
        403: openapi.role_refused(
            "Only the team's lead, an admin or the owner renames it. The body is "
            "checked first: an invalid one is a 400."
        ),
        409: NAME_TAKEN,
        **TEAM_ERRORS,
    },
    examples=[
        OpenApiExample("rename", request_only=True, value={"name": "ERP systems"}),
        OpenApiExample(
            "ERP systems",
            response_only=True,
            value={**ERP, "name": "ERP systems", "roster": ERP_ROSTER},
        ),
    ],
)

teams_destroy = extend_schema(
    operation_id="teams_destroy",
    summary="Delete a team",
    description=(
        "The team and everyone's place in it; their memberships of the "
        "organization stay. A team that still has monitors is not deleted: move "
        "them first, to another team or to organization level, so none moves "
        "without someone deciding where. Who may: an admin or the owner."
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    responses={
        204: OpenApiResponse(description="Deleted. No body."),
        403: openapi.role_refused("Only an admin or the owner deletes teams."),
        409: openapi.error(
            "The team still has monitors; `detail` says how many.",
            has_monitors=(
                "This team has 4 monitors. Move them to another team or to "
                "organization level first."
            ),
        ),
        **TEAM_ERRORS,
    },
)
