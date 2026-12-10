"""The OpenAPI description of /t/<slug>/api-keys/, and of the API key as a way in."""

from typing import Any

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)

from core import openapi
from orgs.limits import Limits
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS
from orgs.policy import KEY_RULES, KeyKind

from .serializers import (
    ApiKeyCreateSerializer,
    ApiKeyPageSerializer,
    ApiKeyQuerySerializer,
    NewApiKeySerializer,
)

# The one key the documentation shows: .gitleaks.toml allows exactly this value.
EXAMPLE_KEY = "pulse_key_MCRgbcPBlAgxc5HFZDU0u7WI5LNicdXlGwXENwYz1UpO2k"
TENANT_PREFIX = "/t/{slug}/"
LONGEST = KEY_RULES[KeyKind.SERVICE].longest_expiry.days


class APIKeyAuthenticationScheme(OpenApiAuthenticationExtension):
    """APIKeyAuthentication as the scheme `apiKeyAuth`."""

    target_class = "apikeys.authentication.APIKeyAuthentication"
    name = "apiKeyAuth"

    def get_security_definition(self, auto_schema: AutoSchema) -> dict[str, Any]:
        return {
            "type": "http",
            "scheme": "bearer",
            "description": "An API key from `POST /t/<slug>/api-keys/`. Accepted "
            "under `/t/<slug>/` only.",
        }


def key_auth_in_organizations_only(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: an API key works under /t/{slug}/ only, so only those
    operations list `apiKeyAuth`, after the person's `bearerAuth`."""
    for path, operations in result["paths"].items():
        for operation in operations.values():
            security = operation.get("security")
            if not security:
                continue
            schemes = [s for s in security if "apiKeyAuth" not in s]
            if path.startswith(TENANT_PREFIX):
                schemes.append({"apiKeyAuth": []})
            operation["security"] = schemes
    return result


ROLE_OR_KEY = openapi.key_refused("`role_not_allowed`: for the owner and admins.")
NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps the answer.", 200, 201
)
KEY_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The key's `id`, from `GET /t/<slug>/api-keys/`.",
    examples=[OpenApiExample("9", value=9)],
)
ERP_KEY = {
    "id": 9,
    "name": "ERP deploy pipeline",
    "prefix": EXAMPLE_KEY[10:18],
    "team": {"id": 3, "name": "ERP"},
    "role": "member",
    "created_at": "2026-12-10T09:00:00Z",
    "expires_at": "2027-03-10T09:00:00Z",
}

api_keys_list = extend_schema(
    operation_id="api_keys_list",
    summary="List the API keys",
    description=(
        "The organization's keys, newest first, expired ones included; revoked ones "
        "only with `?revoked=true`. Never the keys themselves: each was shown once, "
        "when it was made. For the owner and admins. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["api keys"],
    parameters=[
        NO_STORE,
        *TENANT_PARAMETERS,
        ApiKeyQuerySerializer,
        openapi.limit_parameter("Keys"),
        openapi.offset_parameter("newest first"),
    ],
    responses={
        200: ApiKeyPageSerializer,
        400: openapi.field_errors(
            "`revoked` is not a boolean.",
            not_a_boolean={"revoked": ["Must be a valid boolean."]},
        ),
        403: ROLE_OR_KEY,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "One team key",
            response_only=True,
            value={
                "count": 1,
                "next": None,
                "previous": None,
                "results": [
                    {
                        **ERP_KEY,
                        "created_by": {"id": 1, "email": "owner@acme.example"},
                        "last_used_at": "2026-12-10T09:14:00Z",
                        "revoked_at": None,
                    }
                ],
            },
        ),
    ],
)

api_keys_create = extend_schema(
    operation_id="api_keys_create",
    summary="Make an API key",
    description=(
        "Makes a key for the whole organization (`team_id` null, role `admin` or "
        "`member`) or for one team (role `lead` or `member` there), and answers it "
        "in `key`, this once: Pulse keeps only its hash. A script sends it as "
        "`Authorization: Bearer <key>`, under `/t/<slug>/` only. A key is allowed "
        "what a person with its role is, except managing people and keys, and what "
        "needs a recent password: those answer 403 `key_not_allowed`.\n\n"
        "For the owner and admins; the role is checked before the body. An "
        f"organization has at most {Limits().max_api_keys} keys not revoked. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["api keys"],
    parameters=[NO_STORE, *TENANT_PARAMETERS],
    request=ApiKeyCreateSerializer,
    responses={
        201: NewApiKeySerializer,
        400: openapi.field_errors(
            "A field is missing or refused; the role is not one of its scope; or "
            "`team_id` is no team of this organization.",
            role_of_another_scope={"role": ["A team key's role is lead or member."]},
            unknown_team={"team_id": ["No team of this organization has this id."]},
            too_long={
                "expires_in_days": [
                    f"Ensure this value is less than or equal to {LONGEST}."
                ]
            },
        ),
        403: ROLE_OR_KEY,
        409: openapi.limit_reached(
            "The organization has as many keys not revoked as it may: revoke one "
            "first.",
            "max_api_keys",
            Limits().max_api_keys,
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "A key for ERP's pipeline",
            request_only=True,
            value={
                "name": "ERP deploy pipeline",
                "team_id": 3,
                "role": "member",
                "expires_in_days": 90,
            },
        ),
        OpenApiExample(
            "A key for ERP's pipeline",
            response_only=True,
            status_codes=[201],
            value={**ERP_KEY, "key": EXAMPLE_KEY},
        ),
    ],
)

api_keys_destroy = extend_schema(
    operation_id="api_keys_destroy",
    summary="Revoke an API key",
    description=(
        "The key is refused from its next request on. Revoking a revoked key "
        "changes nothing and answers the same. For the owner and admins; the role "
        "is checked before the key is looked up. No body. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["api keys"],
    parameters=[*TENANT_PARAMETERS, KEY_ID],
    request=None,
    responses={
        204: OpenApiResponse(description="Revoked. No body."),
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no key of this organization has this id.",
            no_organization="Not found.",
            no_key="API key 9 not found.",
        ),
    },
)
