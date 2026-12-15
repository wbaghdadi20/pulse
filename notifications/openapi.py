"""The OpenAPI description of /t/<slug>/destinations/."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import (
    ConfirmSerializer,
    DeletedDestinationPageSerializer,
    DestinationChangeSerializer,
    DestinationCreateSerializer,
    DestinationPageSerializer,
    DestinationSerializer,
    NewDestinationSerializer,
    OpenIncidentsSerializer,
)

TAGS = ["destinations"]
FOR_OWNER_AND_ADMINS = (
    "For the owner and admins; the role is checked before any lookup or body. "
    f"{openapi.KEY_REFUSED_TEXT}"
)
ROLE_OR_KEY = openapi.key_refused("`role_not_allowed`: for the owner and admins.")
ROLE_KEY_OR_REAUTH = openapi.key_refused(
    "`role_not_allowed`: for the owner and admins. `reauth_required`: "
    + openapi.REAUTH_REQUIRED_TEXT,
    role_not_allowed=openapi.ROLE_NOT_ALLOWED,
    reauth_required=openapi.REAUTH_REQUIRED,
)
NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps addresses or the secret.", 200, 201
)
ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The destination's `id`, from `GET /t/<slug>/destinations/`.",
    examples=[OpenApiExample("6", value=6)],
)
AFTER = OpenApiParameter(
    "after",
    {"type": "integer", "minimum": 0},
    description="The page after this destination id: `0`, or none, for the first.",
)
LIMIT = openapi.limit_parameter("Destinations")
NOT_FOUND = openapi.error(
    f"{SAME_404} Or no destination of this organization has this id.",
    no_organization="Not found.",
    no_destination="Destination 6 not found.",
)
NAME_TAKEN = openapi.error(
    "A live destination of the organization has this name.",
    name_taken='A destination named "On-call" exists.',
)
OPEN_INCIDENTS = {
    "detail": "This destination has 2 open incidents. Send ?confirm=true to go ahead.",
    "code": "open_incidents",
    "count": 2,
}
OPEN_INCIDENTS_TEXT = (
    "`open_incidents`: the destination was told of incidents that have not ended, "
    "and the change would send their end elsewhere or nowhere; `count` says how "
    "many. Send the request again with `?confirm=true` to go ahead."
)
BAD_CONFIRM = {"confirm": ["Must be a valid boolean."]}
BAD_AFTER = {"after": ["Must be the id of the last row seen, or 0 to start."]}

WEBHOOK = {
    "id": 6,
    "layer": "organization",
    "name": "On-call",
    "type": "webhook",
    "url": "https://hooks.example.com/…",
    "to": None,
    "url_fingerprint": "befde498",
    "status": "active",
    "status_reason": "",
    "secret_created_at": "2026-12-14T09:00:00Z",
    "created_at": "2026-12-14T09:00:00Z",
}
SLACK = {
    **WEBHOOK,
    "id": 7,
    "name": "#ops",
    "type": "slack",
    "url": "https://hooks.slack.example/services/T0123/B0456/…",
    "url_fingerprint": "3f9a01c2",
    "secret_created_at": None,
}
EMAIL = {
    **WEBHOOK,
    "id": 8,
    "name": "Ops mailbox",
    "type": "email",
    "url": None,
    "to": "ops@acme.example",
    "url_fingerprint": None,
    "secret_created_at": None,
}
URL_REFUSALS = {
    "blocked": {"url": ["This address cannot receive alerts."]},
    "does_not_resolve": {"url": ["This host does not resolve."]},
    "malformed": {"url": ["Enter a valid URL."]},
    "not_slack": {"url": ["This is not a Slack incoming webhook URL."]},
    "bad_address": {"to": ["Enter a valid email address."]},
}

destinations_list = extend_schema(
    operation_id="destinations_list",
    summary="List the destinations",
    description=(
        "Where the organization's alerts go, oldest first, deleted ones left out. "
        "Never a sealed URL or a secret: a webhook's and a Slack destination's URL "
        "show only their scheme and host. Pages: `?after=<last id>&limit=`; "
        f"follow `next` until it is null. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, AFTER, LIMIT],
    responses={
        200: DestinationPageSerializer,
        400: openapi.field_errors(
            "`after` is not a number of 0 or more.", bad_after=BAD_AFTER
        ),
        403: ROLE_OR_KEY,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "One of each type",
            response_only=True,
            value={"next": None, "results": [WEBHOOK, SLACK, EMAIL]},
        )
    ],
)

destinations_create = extend_schema(
    operation_id="destinations_create",
    summary="Add a destination",
    description=(
        "A `webhook` (`url`), a `slack` incoming webhook (`url`) or an `email` "
        "address (`to`). A URL must be http or https on a public address, judged "
        "as monitors' are, and is kept sealed; a Slack URL must start with this "
        "Pulse's Slack base and have three parts. A webhook's signing secret is in "
        "`secret`, in this answer only. Email needs mail set up on this Pulse. "
        "Needs a recent password, asked before the body is read: a new "
        f"destination receives every alert. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS],
    request=DestinationCreateSerializer,
    responses={
        201: NewDestinationSerializer,
        400: openapi.field_errors(
            "A field is missing, refused, or does not apply to the type; the URL "
            "or address is refused; or email is not set up.",
            **URL_REFUSALS,
            foreign_field={
                "to": ["This field does not apply to a webhook destination."]
            },
            mail_off={"type": ["Email is not set up on this Pulse."]},
        ),
        403: ROLE_KEY_OR_REAUTH,
        409: NAME_TAKEN,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "A webhook",
            request_only=True,
            value={
                "name": "On-call",
                "type": "webhook",
                "url": "https://hooks.example.com/T0/abc123",
            },
        ),
        OpenApiExample(
            "A Slack channel",
            request_only=True,
            value={
                "name": "#ops",
                "type": "slack",
                "url": "https://hooks.slack.example/services/T0123/B0456/abc",
            },
        ),
        OpenApiExample(
            "A mailbox",
            request_only=True,
            value={"name": "Ops mailbox", "type": "email", "to": "ops@acme.example"},
        ),
        OpenApiExample(
            "A webhook",
            response_only=True,
            status_codes=[201],
            value={**WEBHOOK, "secret": "whsec_" + "x" * 43},
        ),
        OpenApiExample(
            "A Slack channel",
            response_only=True,
            status_codes=[201],
            value={**SLACK, "secret": None},
        ),
        OpenApiExample(
            "A mailbox",
            response_only=True,
            status_codes=[201],
            value={**EMAIL, "secret": None},
        ),
    ],
)

destinations_deleted = extend_schema(
    operation_id="destinations_deleted_list",
    summary="List the deleted destinations",
    description=(
        "Those that can still be restored: until `purge_after`. Same pages as "
        f"the list. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, AFTER, LIMIT],
    responses={
        200: DeletedDestinationPageSerializer,
        400: openapi.field_errors(
            "`after` is not a number of 0 or more.", bad_after=BAD_AFTER
        ),
        403: ROLE_OR_KEY,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "One deleted",
            response_only=True,
            value={
                "next": None,
                "results": [
                    {
                        **WEBHOOK,
                        "deleted_at": "2026-12-14T10:00:00Z",
                        "purge_after": "2026-12-21T10:00:00Z",
                    }
                ],
            },
        )
    ],
)

destinations_retrieve = extend_schema(
    operation_id="destinations_retrieve",
    summary="Read a destination",
    description=f"A live destination. {FOR_OWNER_AND_ADMINS}",
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, ID],
    responses={
        200: DestinationSerializer,
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[OpenApiExample("A webhook", response_only=True, value=WEBHOOK)],
)

destinations_update = extend_schema(
    operation_id="destinations_partial_update",
    summary="Change a destination",
    description=(
        "Any of `name`, `status` and the type's `url` or `to`. A new URL or address "
        "is judged as on create, then needs a recent password: it redirects every "
        "alert. A webhook keeps its secret. `status` `inactive` stops everything "
        "going to it, as after a leaked URL: its deliveries not yet sent are "
        "skipped. Switching it back to `active` needs a recent password too, and "
        "sends none of them. The type cannot change. Order of answers: 404, then 409 "
        "for a URL no key opens, then 400, then 403 `reauth_required`, then 409 "
        "`open_incidents` for a new URL or address. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, ID, ConfirmSerializer],
    request=DestinationChangeSerializer,
    responses={
        200: DestinationSerializer,
        400: openapi.field_errors(
            "A field is refused or does not apply to the type, the URL or address "
            "is refused, `type` was sent, or `confirm` is not a boolean.",
            **URL_REFUSALS,
            bad_confirm=BAD_CONFIRM,
            type_cannot_change={
                "type": ["The type of a destination cannot change. Create another one."]
            },
        ),
        403: ROLE_KEY_OR_REAUTH,
        409: OpenApiResponse(
            PolymorphicProxySerializer(
                component_name="DestinationChangeConflict",
                serializers=[openapi.ErrorSerializer, OpenIncidentsSerializer],
                resource_type_field_name=None,
            ),
            "A live destination of the organization has this name, or a new URL was "
            "sent for a webhook whose sealed URL no configured key opens: delete it "
            f"and create it again. {OPEN_INCIDENTS_TEXT}",
            openapi.examples(
                name_taken={"detail": 'A destination named "On-call" exists.'},
                credentials_unreadable={
                    "detail": "Destination 6 was sealed with a key Pulse no longer "
                    "has, so its URL cannot be changed. Delete it and create it again."
                },
                open_incidents=OPEN_INCIDENTS,
            ),
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[
        OpenApiExample("Turn it off", request_only=True, value={"status": "inactive"}),
        OpenApiExample(
            "A new URL",
            request_only=True,
            value={"url": "https://hooks.example.com/T0/def456"},
        ),
        OpenApiExample(
            "Turned off",
            response_only=True,
            value={**WEBHOOK, "status": "inactive"},
        ),
    ],
)

destinations_destroy = extend_schema(
    operation_id="destinations_destroy",
    summary="Delete a destination",
    description=(
        "It stops receiving anything and can be restored until `purge_after`, "
        "`PULSE_GRACE_DAYS` later; its deliveries not yet sent are skipped, and "
        "restoring it brings none back. Needs a recent password, asked before the "
        "lookup. Order of answers: 403 `reauth_required`, then 400 for `confirm`, "
        f"then 404, then 409 `open_incidents`. No body. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID, ConfirmSerializer],
    request=None,
    responses={
        204: OpenApiResponse(description="Deleted. No body."),
        400: openapi.field_errors(
            "`confirm` is not a boolean.", bad_confirm=BAD_CONFIRM
        ),
        403: ROLE_KEY_OR_REAUTH,
        409: OpenApiResponse(
            OpenIncidentsSerializer,
            OPEN_INCIDENTS_TEXT,
            openapi.examples(open_incidents=OPEN_INCIDENTS),
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
)

destinations_restore = extend_schema(
    operation_id="destinations_restore",
    summary="Restore a deleted destination",
    description=(
        "Back as it was when deleted, an inactive one inactive. Until its "
        "`purge_after`; after that, 404. Needs a recent password, asked before "
        f"the lookup. No body. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, ID],
    request=None,
    responses={
        200: DestinationSerializer,
        403: ROLE_KEY_OR_REAUTH,
        409: NAME_TAKEN,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[OpenApiExample("Restored", response_only=True, value=WEBHOOK)],
)
