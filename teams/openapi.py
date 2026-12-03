"""The OpenAPI description of /t/<slug>/teams/..."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema

from core import openapi
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import TeamDetailSerializer, TeamPageSerializer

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

LEAD = {"id": 13, "email": "lead@acme.example"}
ERP = {
    "id": 3,
    "name": "ERP",
    "members": 2,
    "leads": [LEAD],
    "created_at": "2026-12-01T09:00:00Z",
}

teams_list = extend_schema(
    operation_id="teams_list",
    summary="List the teams",
    description=(
        "Every team of this organization, by name, with how many people are in "
        "each and its leads. Every member may read them. No call creates a team "
        "yet."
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
    responses={
        200: TeamDetailSerializer,
        **openapi.TOKEN_ERRORS,
        404: TEAM_NOT_FOUND,
    },
    examples=[
        OpenApiExample(
            "ERP",
            response_only=True,
            value={
                **ERP,
                "roster": [
                    {
                        "id": 14,
                        "email": "dev@acme.example",
                        "role": "member",
                        "added_at": "2026-12-01T09:05:00Z",
                    },
                    {**LEAD, "role": "lead", "added_at": "2026-12-01T09:01:00Z"},
                ],
            },
        ),
    ],
)
