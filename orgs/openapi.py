"""The OpenAPI description of /me/organizations and /t/<slug>/."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema

from core import openapi

from . import slugs
from .serializers import (
    MembershipSerializer,
    OrganizationChangeSerializer,
    OrganizationSerializer,
)

SAME_404 = (
    "No such organization, or the caller is not a member of it: both answer the "
    "same status, body and headers."
)
NOT_FOUND = openapi.error(SAME_404, not_found="Not found.")

SLUG = OpenApiParameter(
    "slug",
    {
        "type": "string",
        "minLength": slugs.MIN_LENGTH,
        "maxLength": slugs.MAX_LENGTH,
        "pattern": f"^{slugs.PATTERN.pattern}$",
    },
    OpenApiParameter.PATH,
    description=(
        "The organization's slug, its short name: "
        f"{slugs.MIN_LENGTH} to {slugs.MAX_LENGTH} lowercase letters, digits and "
        "single hyphens, starting with a letter. An organization that does not "
        "exist and one the caller is not a member of answer the same 404."
    ),
    examples=[OpenApiExample("acme", value="acme")],
)

# The 403 of every action a role may not do (orgs/policy.py). The body alone too,
# for an action that also needs a recent password: one 403 with both examples.
ROLE_NOT_ALLOWED_BODY = (
    "Your role in this organization does not allow this.",
    "role_not_allowed",
)
ROLE_NOT_ALLOWED = openapi.coded_error(
    "Your role in this organization does not allow this action: `GET /t/<slug>/` "
    "says which role you have.",
    role_not_allowed=ROLE_NOT_ALLOWED_BODY,
)

# What every /t/<slug>/ operation that needs a token adds.
TENANT_PARAMETERS = [SLUG, *openapi.TOKEN_PARAMETERS]
TENANT_ERRORS = {**openapi.TOKEN_ERRORS, 404: NOT_FOUND}


ACME = {
    "slug": "acme",
    "name": "Acme",
    "role": "owner",
    "created_at": "2026-11-25T09:00:00Z",
    "status_origins": ["https://status.acme.example"],
}

me_organizations_list = extend_schema(
    operation_id="me_organizations_list",
    summary="List your organizations",
    description=(
        "Every organization you are a member of, by name, with your role in each: "
        "`[]` for none. Not paginated. Use a `slug` from here in `/t/<slug>/` URLs."
    ),
    tags=["organizations"],
    parameters=openapi.TOKEN_PARAMETERS,
    responses={200: MembershipSerializer(many=True), **openapi.TOKEN_ERRORS},
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            # A list answer: drf-spectacular puts the example in a list itself.
            value={"slug": "acme", "name": "Acme", "role": "owner"},
        ),
    ],
)

organization_retrieve = extend_schema(
    operation_id="organization_retrieve",
    summary="Get the organization",
    description=(
        "The organization as you see it: its slug and name, your role, when it was "
        "created and its `status_origins`."
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    responses={200: OrganizationSerializer, **TENANT_ERRORS},
    examples=[OpenApiExample("Acme", response_only=True, value=ACME)],
)

organization_partial_update = extend_schema(
    operation_id="organization_partial_update",
    summary="Change the organization's status origins",
    description=(
        "Replaces `status_origins`, the websites whose pages may read the status "
        "API from a browser: `[]` removes them all. A list with one bad entry is "
        "refused whole, naming the first one; nothing is saved. No wildcard, path, "
        "query, user info or default port. The slug and the name cannot change: "
        "sent anyway, they are ignored. For the owner and admins; a member gets "
        "`403` before the body is read."
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    request=OrganizationChangeSerializer,
    responses={
        200: OrganizationSerializer,
        400: openapi.field_errors(
            "`status_origins` is not a list of origins.",
            with_a_path={
                "status_origins": [
                    "https://status.acme.example/: a path is not allowed, not even /"
                ]
            },
        ),
        403: ROLE_NOT_ALLOWED,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={"status_origins": ["https://status.acme.example"]},
        ),
        OpenApiExample("Acme", response_only=True, status_codes=[200], value=ACME),
    ],
)
