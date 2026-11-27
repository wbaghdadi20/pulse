"""The OpenAPI description of /me/organizations and /t/<slug>/."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema

from core import openapi

from . import slugs
from .serializers import MembershipSerializer, OrganizationSerializer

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

# What every /t/<slug>/ operation that needs a token adds.
TENANT_PARAMETERS = [SLUG, *openapi.TOKEN_PARAMETERS]
TENANT_ERRORS = {**openapi.TOKEN_ERRORS, 404: NOT_FOUND}


ACME_ID = "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07"
ACME = {
    "organization_id": ACME_ID,
    "slug": "acme",
    "name": "Acme",
    "role": "owner",
    "created_at": "2026-11-25T09:00:00Z",
}

me_organizations_list = extend_schema(
    operation_id="me_organizations_list",
    summary="List your organizations",
    description=(
        "Every organization you are a member of, by name, with your role in each: "
        "`[]` for none. Not paginated. Use a `slug` from here in `/t/<slug>/` URLs; "
        "`organization_id` is the organization's public id, which never changes."
    ),
    tags=["organizations"],
    parameters=openapi.TOKEN_PARAMETERS,
    responses={200: MembershipSerializer(many=True), **openapi.TOKEN_ERRORS},
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            # A list answer: drf-spectacular puts the example in a list itself.
            value={
                "organization_id": ACME_ID,
                "slug": "acme",
                "name": "Acme",
                "role": "owner",
            },
        ),
    ],
)

organization_retrieve = extend_schema(
    operation_id="organization_retrieve",
    summary="Get the organization",
    description=(
        "The organization as you see it: its id, slug and name, your role, and when "
        "it was created. A script that keeps a slug can compare `organization_id` "
        "with the one it stored before acting: a slug may be given to another "
        "organization once its organization is gone."
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    responses={200: OrganizationSerializer, **TENANT_ERRORS},
    examples=[OpenApiExample("Acme", response_only=True, value=ACME)],
)
