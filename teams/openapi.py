"""The OpenAPI description of /t/<slug>/teams/..."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)

from core import openapi
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import (
    RosterEntrySerializer,
    TeamChangeSerializer,
    TeamDetailSerializer,
    TeamMemberAddSerializer,
    TeamPageSerializer,
    TeamRoleChangeSerializer,
    TeamWriteSerializer,
)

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

TEAM_ERRORS = {**openapi.TENANT_TOKEN_ERRORS, 404: TEAM_NOT_FOUND}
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
    "degraded_latency_ms": 800,
    "availability_target": "99.900",
    "availability_target_from": "2026-12-02",
    "availability_target_in_force": "99.900",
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
    "degraded_latency_ms": None,
    "availability_target": None,
    "availability_target_from": None,
    "availability_target_in_force": None,
    "members": 0,
    "leads": [],
    "created_at": "2026-12-03T09:00:00Z",
    "roster": [],
}

teams_create = extend_schema(
    operation_id="teams_create",
    summary="Create a team",
    description=(
        "A team of this organization, with nobody in it, no monitor and no "
        "default threshold or availability target. Its name is unique in the "
        "organization, ignoring case, and spaces before and after it are dropped. "
        "Who may: an admin or the owner. Then move monitors into it with `PUT "
        "/t/<slug>/monitors/<id>/team/`."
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
    summary="Change a team",
    description=(
        "Changes the fields sent, the others stay: its `name`, unique in the "
        "organization, ignoring case, and its `degraded_latency_ms`, the "
        "slow-response threshold of its monitors that set none of their own "
        "(`null`: none). A new default applies from each monitor's next check on, "
        "and turns latency incidents on for those monitors. And its "
        "`availability_target`, a percent from 90 to 99.999 that the reliability "
        "report judges the team's mean availability by (`null`: none); its "
        "monitors do not take it. A change of target is dated from the next UTC day, "
        "`availability_target_from`; the last one of a day replaces those before it, "
        "and sending the target in force cancels it. Who may: the team's "
        "lead, an admin or the owner. Its monitors and people stay as they are."
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    request=TeamChangeSerializer,
    responses={
        200: TeamDetailSerializer,
        400: openapi.field_errors(
            "`name` is blank or too long, `degraded_latency_ms` is not a number "
            "from 1 to 29999, or `availability_target` is not a number from 90 to "
            "99.999 with at most 3 decimals.",
            **NAME_ERRORS,
            threshold_too_high={
                "degraded_latency_ms": [
                    "Ensure this value is less than or equal to 29999."
                ]
            },
            target_out_of_range={
                "availability_target": [
                    "Ensure this value is greater than or equal to 90."
                ]
            },
        ),
        403: openapi.role_refused(
            "Only the team's lead, an admin or the owner changes it. The body is "
            "checked first: an invalid one is a 400."
        ),
        409: NAME_TAKEN,
        **TEAM_ERRORS,
    },
    examples=[
        OpenApiExample("rename", request_only=True, value={"name": "ERP systems"}),
        OpenApiExample(
            "slow above 800 ms", request_only=True, value={"degraded_latency_ms": 800}
        ),
        OpenApiExample(
            "a 99.9% target", request_only=True, value={"availability_target": "99.9"}
        ),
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
        "without someone deciding where. Nor one with API keys neither revoked nor "
        "expired: revoke them first; its ended keys go with it. Nor one that alert routes "
        "filter on, disabled ones too: change or delete them first (`GET "
        "/t/<slug>/routes/`), so none starts to send every team's alerts. Who may: an "
        "admin or the owner, or an organization `admin` key."
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    responses={
        204: OpenApiResponse(description="Deleted. No body."),
        403: openapi.role_refused("Only an admin or the owner deletes teams."),
        409: openapi.error(
            "The team still has API keys in use, alert routes that filter on it, or "
            "monitors; `detail` says how many, of the first of these that it has.",
            has_keys="This team has 2 API keys in use. Revoke them first.",
            has_routes="2 routes filter on this team. Change or delete them first.",
            has_monitors=(
                "This team has 4 monitors. Move them to another team or to "
                "organization level first."
            ),
        ),
        **TEAM_ERRORS,
    },
)


MEMBERSHIP_ID = OpenApiParameter(
    "membership_id",
    int,
    OpenApiParameter.PATH,
    description="Their membership's id: `id` in the team's roster, "
    "`GET /t/<slug>/teams/<id>/`.",
    examples=[OpenApiExample("14", value=14)],
)
TEAM_MEMBER_NOT_FOUND = openapi.error(
    f"{SAME_404} Or no such team, or that membership is not in it.",
    no_organization="Not found.",
    no_team="Team 3 not found.",
    not_in_team="Membership 14 is not in team 3.",
)
ROLE_ERRORS = {
    "missing": {"role": ["This field is required."]},
    "not_a_team_role": {"role": ['"admin" is not a valid choice.']},
}
DEV = {
    "id": 14,
    "email": "dev@acme.example",
    "role": "member",
    "added_at": "2026-12-01T09:05:00Z",
}

team_members_create = extend_schema(
    operation_id="team_members_create",
    summary="Put someone in a team",
    description=(
        "An active member of this organization, named by their email, joins the "
        "team as `member` or `lead`. Who may: the team's lead, as `member`; an "
        "admin or the owner, in either role. A person may be in several teams, "
        "with a role in each. In this order: a team that is not there is a 404, an "
        "invalid body a 400, a role that may not add a 403, and only then an email "
        "that is no active member's a 400: whether an email is a member's is for "
        "those who may add to learn. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID],
    request=TeamMemberAddSerializer,
    responses={
        201: RosterEntrySerializer,
        400: openapi.field_errors(
            "`email` or `role` is missing or invalid, or no active member of this "
            "organization has this email: the same answer for an email with no "
            "account and for another organization's member's.",
            not_a_member={
                "email": ["No active member of this organization has this email."]
            },
            invalid_email={"email": ["Enter a valid email address."]},
            **ROLE_ERRORS,
        ),
        403: openapi.key_refused(
            "The team's lead, an admin or the owner puts someone in it as `member`; "
            "only an admin or the owner as `lead`."
        ),
        409: openapi.error(
            "They are in the team already, in either role: `PATCH` changes a role.",
            already_in_team="dev@acme.example is already in this team.",
        ),
        **TEAM_ERRORS,
    },
    examples=[
        OpenApiExample(
            "a member",
            request_only=True,
            value={"email": "dev@acme.example", "role": "member"},
        ),
        OpenApiExample("a member", response_only=True, value=DEV),
    ],
)

team_members_partial_update = extend_schema(
    operation_id="team_members_partial_update",
    summary="Change someone's role in a team",
    description=(
        "Makes a member of the team its lead, or a lead a member; the same role "
        "again changes nothing. A team may have several leads, or none: the owner "
        "and admins do a lead's work for it. Who may: an admin or the owner. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID, MEMBERSHIP_ID],
    request=TeamRoleChangeSerializer,
    responses={
        200: RosterEntrySerializer,
        400: openapi.field_errors("`role` is missing or invalid.", **ROLE_ERRORS),
        403: openapi.key_refused(
            "Only an admin or the owner makes or unmakes a lead. The body is "
            "checked first: an invalid one is a 400."
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        404: TEAM_MEMBER_NOT_FOUND,
    },
    examples=[
        OpenApiExample("lead", request_only=True, value={"role": "lead"}),
        OpenApiExample("lead", response_only=True, value={**DEV, "role": "lead"}),
    ],
)

team_members_destroy = extend_schema(
    operation_id="team_members_destroy",
    summary="Take someone out of a team, or leave it",
    description=(
        "Their place in the team ends; their membership of the organization, and "
        "their other teams, stay. Who may: anyone, for themselves (leaving); the "
        "team's lead, for a `member`; an admin or the owner, for anyone. The last "
        "lead may leave or be taken out: the owner and admins do a lead's work for "
        "a team with none. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["teams"],
    parameters=[*TENANT_PARAMETERS, TEAM_ID, MEMBERSHIP_ID],
    responses={
        204: OpenApiResponse(description="Done. No body."),
        403: openapi.key_refused(
            "Someone else, and the caller's roles do not allow it: only an admin or "
            "the owner takes a lead out, and only they or the team's lead a member."
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        404: TEAM_MEMBER_NOT_FOUND,
    },
)
