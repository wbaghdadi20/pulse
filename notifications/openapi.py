"""The OpenAPI description of /t/<slug>/destinations/ and /t/<slug>/deliveries/."""

from datetime import UTC, datetime

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .errors import NotRetried, RetryRefused, RotationInProgress
from .serializers import (
    ConfirmSerializer,
    DeletedDestinationPageSerializer,
    DeliveryDetailSerializer,
    DeliveryFilterSerializer,
    DeliveryPageSerializer,
    DeliveryRetriedSerializer,
    DestinationChangeSerializer,
    DestinationCreateSerializer,
    DestinationPageSerializer,
    DestinationSerializer,
    NewDestinationSerializer,
    OpenIncidentsSerializer,
    RotatedSerializer,
    RotateSerializer,
    RotationInProgressSerializer,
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
CREDENTIALS_UNREADABLE = (
    "Destination 6 was sealed with a key Pulse no longer has, so its URL and its "
    "secret cannot be changed. Delete it and create it again."
)
ROTATION_IN_PROGRESS = {
    "detail": str(RotationInProgress(datetime(2026, 12, 27, 9, tzinfo=UTC))),
    "code": "rotation_in_progress",
    "previous_valid_until": "2026-12-27T09:00:00Z",
}
BAD_CONFIRM = {"confirm": ["Must be a valid boolean."]}
BAD_AFTER = {"after": ["Must be the id of the last row seen, or 0 to start."]}

WEBHOOK = {
    "id": 6,
    "layer": "organization",
    "name": "On-call",
    "type": "webhook",
    "url": "https://hooks.example.com/…",
    "to": None,
    "status": "active",
    "status_reason": "",
    "secret_created_at": "2026-12-14T09:00:00Z",
    "created_at": "2026-12-14T09:00:00Z",
    "last_ping": {
        "at": "2026-12-14T09:00:01Z",
        "status_code": 200,
        "duration_ms": 184,
        "error": "",
        "confirmed_by": "receiver",
    },
    "health": {
        "state": "working",
        "since": "2026-12-14T09:00:01Z",
        "observed_at": "2026-12-14T09:40:12Z",
        "reason": None,
    },
}
SLACK = {
    **WEBHOOK,
    "id": 7,
    "name": "#ops",
    "type": "slack",
    "url": "https://hooks.slack.example/services/T0123/B0456/…",
    "secret_created_at": None,
    "last_ping": {
        "at": "2026-12-14T09:00:01Z",
        "status_code": 404,
        "duration_ms": 97,
        "error": "404",
        "confirmed_by": None,
    },
    "health": {
        "state": "failing",
        "since": "2026-12-14T09:00:01Z",
        "observed_at": "2026-12-14T09:00:01Z",
        "reason": "receiver_refused",
    },
}
EMAIL = {
    **WEBHOOK,
    "id": 8,
    "name": "Ops mailbox",
    "type": "email",
    "url": None,
    "to": "ops@acme.example",
    "secret_created_at": None,
    "last_ping": None,
    "health": {"state": "untested", "since": None, "observed_at": None, "reason": None},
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
        **openapi.LOOKUP_ERRORS,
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
            value={**WEBHOOK, "secret": "whsec_" + "x" * 43 + "="},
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
                        "purge_after": "2027-01-13T10:00:00Z",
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
        "sends none of them, except one that was `sending` at the switch-off, if it is "
        "active again before the worker has finished with it. The type cannot change. "
        "Order of answers: 404, then 409 for a URL no key opens, then 400, then 403 "
        "`reauth_required`, then 409 `open_incidents` for a new URL or address. "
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
                credentials_unreadable={"detail": CREDENTIALS_UNREADABLE},
                open_incidents=OPEN_INCIDENTS,
            ),
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        **openapi.LOOKUP_ERRORS,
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

destinations_rotate = extend_schema(
    operation_id="destinations_rotate",
    summary="Replace a webhook's signing secret",
    description=(
        "`planned`: for 24 hours `webhook-signature` carries two signatures, the new "
        "secret's and the old one's, separated by a space, so the receiver installs "
        "the new one without refusing an alert. `immediate`, for a leaked secret: the old one is "
        "destroyed and stops signing at once, except for a request already being "
        "sent; alerts the receiver refuses with 401, 403 or 404 until it has the "
        "new one are retried like any other temporary failure, for a time counted "
        "from each alert's first attempt, then `failed`, and can be sent again by "
        "hand, except an incident's opening whose ending was already sent (409 "
        "`superseded`). Pulse only stops signing with the old secret: "
        "remove it from the receiver too. One planned rotation at a time: another "
        "answers 409 `rotation_in_progress` until the 24 hours are over or the old "
        "secret is ended (`DELETE .../previous-secret/`), since the "
        "receiver may still hold only that one. `immediate` is always "
        "possible. A Slack URL is replaced by changing "
        "`url`. Needs a recent password. Order of answers: 403 `reauth_required`, "
        f"then 404, then 400, then 409. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, ID],
    request=RotateSerializer,
    responses={
        200: RotatedSerializer,
        400: openapi.field_errors(
            "`mode` is missing or unknown, or the destination is not a webhook.",
            bad_mode={"mode": ['"forced" is not a valid choice.']},
            no_secret={
                "type": [
                    "A Slack or email destination has no secret to rotate; change "
                    "its URL instead."
                ]
            },
        ),
        403: ROLE_KEY_OR_REAUTH,
        409: OpenApiResponse(
            PolymorphicProxySerializer(
                component_name="DestinationRotateConflict",
                serializers=[openapi.ErrorSerializer, RotationInProgressSerializer],
                resource_type_field_name=None,
            ),
            "`rotation_in_progress`: a planned rotation was asked for while another "
            "is under way. Without a `code`: no configured key opens the webhook's "
            "sealed URL, so delete it and create it again.",
            openapi.examples(
                rotation_in_progress=ROTATION_IN_PROGRESS,
                credentials_unreadable={"detail": CREDENTIALS_UNREADABLE},
            ),
        ),
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
    },
    examples=[
        OpenApiExample("Planned", request_only=True, value={"mode": "planned"}),
        OpenApiExample("After a leak", request_only=True, value={"mode": "immediate"}),
        OpenApiExample(
            "Planned",
            response_only=True,
            value={
                "secret": "whsec_" + "x" * 43 + "=",
                "previous_valid_until": "2026-12-27T09:00:00Z",
            },
        ),
        OpenApiExample(
            "After a leak",
            response_only=True,
            value={
                "secret": "whsec_" + "x" * 43 + "=",
                "previous_valid_until": None,
            },
        ),
    ],
)

destinations_previous_secret_destroy = extend_schema(
    operation_id="destinations_previous_secret_destroy",
    summary="End the old secret of a planned rotation",
    description=(
        "For when the receiver has the new secret before the 24 hours are over: "
        "requests are signed with the new one only from now on, and another planned "
        "rotation can begin. A receiver that still has the old secret refuses from "
        "then on. The old one cannot be brought back. With no old secret signing, "
        "204 too, and nothing changes. The role is checked before the lookup; no "
        f"recent password is needed. No body. {FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    responses={
        204: OpenApiResponse(description="No old secret signs. No body."),
        403: ROLE_OR_KEY,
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


destinations_ping = extend_schema(
    operation_id="destinations_ping",
    summary="Send a destination a test",
    description=(
        "Queues one test message to an active destination and answers 202 at once; "
        "the worker sends it the way it sends alerts (a webhook a signed `ping` "
        "event, Slack and mail a line naming the destination) and writes the "
        "result on the destination: `last_ping`, and `health`. Nothing appears in "
        "the delivery log. A new destination is tested once by itself. At most 1 "
        "test of a destination a clock minute and 10 a clock hour. No body. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, ID],
    request=None,
    responses={
        202: OpenApiResponse(description="Queued. No body."),
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
        409: openapi.coded_error(
            "The destination is inactive: switch it on to test it.",
            inactive=(
                "Destination 6 is inactive. Switch it on to test it.",
                "destination_inactive",
            ),
        ),
        429: openapi.tenant_throttled(
            "Or this destination was tested this clock minute, or 10 times this "
            "clock hour: `limit` is `destination_pings_per_minute` or "
            "`destination_pings_per_hour`.",
            tested_this_minute={
                "detail": openapi.THROTTLED_TEXT,
                "limit": "destination_pings_per_minute",
            },
            tested_too_often_this_hour={
                "detail": openapi.THROTTLED_TEXT,
                "limit": "destination_pings_per_hour",
            },
        ),
        503: openapi.error(
            "The tests cannot be counted right now. Try again after `Retry-After` "
            "seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
        ),
    },
)

# --- the delivery log ----------------------------------------------------------------

DELIVERY_TAGS = ["deliveries"]
DELIVERY_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The delivery's `id`, from `GET /t/<slug>/deliveries/`.",
    examples=[OpenApiExample("41", value=41)],
)
BEFORE = OpenApiParameter(
    "before",
    {"type": "integer", "minimum": 1},
    description="The page after this delivery id, from `next`; none for the newest.",
)
BAD_BEFORE = {"before": ["Must be the id of the last row seen, from `next`."]}
DELIVERY_NOT_FOUND = openapi.error(
    f"{SAME_404} Or no delivery of this organization has this id.",
    no_organization="Not found.",
    no_delivery="Delivery 41 not found.",
)
FAILED_DELIVERY = {
    "id": 41,
    "delivery_id": "2f1c8a4e-6b0d-4c7e-9a51-0d3f6e2b7c19",
    "event_id": "9b2e5d17-3a4f-4e8c-b6d0-71c5a9e2f408",
    "notification_id": 40,
    "kind": "incident.opened",
    "monitor_id": 12,
    "destination": {
        "id": 6,
        "name": "On-call",
        "layer": "organization",
        "type": "webhook",
    },
    "status": "failed",
    "reason": "retry_window_ended",
    "attempts": 2,
    "last_status_code": 503,
    "last_error": "503",
    "created_at": "2026-12-14T03:12:00Z",
    "sent_at": None,
    "confirmed_by": None,
    "next_attempt_at": None,
    "retry_until": None,
    "expires_at": None,
    "fallback": False,
    "content_purged_at": None,
}
WAITING_DELIVERY = {
    **FAILED_DELIVERY,
    "id": 42,
    "delivery_id": "c4d7e0a2-58b1-4f39-8e6a-2b9d1f07c3e5",
    "destination": {
        "id": 8,
        "name": "Ops mailbox",
        "layer": "organization",
        "type": "email",
    },
    "status": "pending",
    "reason": "",
    "attempts": 1,
    "last_status_code": 421,
    "last_error": "recipient_refused",
    "next_attempt_at": "2026-12-14T03:12:31Z",
    "retry_until": "2026-12-14T03:42:00Z",
    "expires_at": "2026-12-16T03:12:00Z",
}
SENT_DELIVERY = {
    **FAILED_DELIVERY,
    "id": 43,
    "delivery_id": "71a3f9c0-2e84-4d5b-a1c6-8f0e3b9d2a47",
    "destination": {"id": 7, "name": "#ops", "layer": "organization", "type": "slack"},
    "status": "sent",
    "reason": "",
    "attempts": 1,
    "last_status_code": 200,
    "last_error": "",
    "sent_at": "2026-12-14T03:12:01Z",
    "confirmed_by": "receiver",
}

deliveries_list = extend_schema(
    operation_id="deliveries_list",
    summary="List the deliveries",
    description=(
        "Every delivery of a notification to a destination, newest first: whether "
        "it was sent, who accepted it, why not, and when it is tried again. Those "
        "`failed`, `expired` or `skipped` are what was not sent (`?status=`), kept "
        "with their attempts until their retention ends. Pages: "
        "`?before=<last id>&limit=`; follow `next` until it is null. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=DELIVERY_TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, DeliveryFilterSerializer, BEFORE, LIMIT],
    responses={
        200: DeliveryPageSerializer,
        400: openapi.field_errors(
            "A filter is not of its type, `to` is not later than `from`, or "
            "`before` is not an id.",
            bad_status={"status": ['"lost" is not a valid choice.']},
            no_offset={"from": ["A time as 2026-12-14T10:00:00Z, with its offset."]},
            empty_window={"to": ["Must be later than `from`."]},
            bad_before=BAD_BEFORE,
        ),
        403: ROLE_OR_KEY,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Failed, waiting and sent",
            response_only=True,
            value={
                "next": "https://pulse.example/t/acme/deliveries/?limit=3&before=41",
                "results": [SENT_DELIVERY, WAITING_DELIVERY, FAILED_DELIVERY],
            },
        )
    ],
)

deliveries_retrieve = extend_schema(
    operation_id="deliveries_retrieve",
    summary="Read a delivery",
    description=(
        "A delivery, every attempt it had in number order, and its cycles: a "
        "manual retry ends one and starts the next. Where each attempt went is "
        "shown as the destination shows it, never the sealed URL. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=DELIVERY_TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, DELIVERY_ID],
    responses={
        200: DeliveryDetailSerializer,
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: DELIVERY_NOT_FOUND,
    },
    examples=[
        OpenApiExample(
            "Failed after its window",
            response_only=True,
            value={
                **FAILED_DELIVERY,
                "attempt_list": [
                    {
                        "number": number,
                        "started_at": started,
                        "finished_at": started,
                        "outcome": "error",
                        "status_code": 503,
                        "error": "503",
                        "duration_ms": 212,
                        "url": "https://hooks.example.com/…",
                        "to": None,
                    }
                    for number, started in (
                        (1, "2026-12-14T03:12:00Z"),
                        (2, "2026-12-14T03:42:00Z"),
                    )
                ],
                "cycles": [
                    {
                        "first_attempt": 1,
                        "last_attempt": 2,
                        "ended_status": "failed",
                        "reason": "retry_window_ended",
                        "error": "503",
                        "retried_by": None,
                        "retried_at": None,
                    }
                ],
            },
        )
    ],
)


deliveries_retry = extend_schema(
    operation_id="deliveries_retry",
    summary="Send a delivery again",
    description=(
        "Sends a `failed` or `expired` delivery again: it is `pending` at once, "
        "queued for the worker, and starts a new cycle of attempts with a new retry "
        "window, its earlier attempts kept and numbered on, sent with the same "
        "`webhook-id`. An incident's opening sent again brings its ending after it: "
        "a failed or expired ending is sent again too, and one the destination was "
        "never owed is made. Checked in this order: the delivery, then its "
        "destination (deleted: 404), then the 409 codes as listed, then the hour's "
        "count. At most 60 an hour per organization. Takes no body. "
        f"{FOR_OWNER_AND_ADMINS}"
    ),
    tags=DELIVERY_TAGS,
    parameters=[NO_STORE, *TENANT_PARAMETERS, DELIVERY_ID],
    request=None,
    responses={
        202: DeliveryRetriedSerializer,
        403: ROLE_OR_KEY,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no delivery of this organization has this id, or its "
            "destination was deleted.",
            no_organization="Not found.",
            no_delivery="Delivery 41 not found.",
            destination_deleted="Delivery 41 went to destination 6, which was deleted.",
        ),
        409: openapi.coded_error(
            "Not sent again: `in_progress` (pending or being sent), `already_sent`, "
            "`not_retryable` (skipped: cancelled), `content_purged` (a purge removed "
            "what it said), `destination_inactive`, `superseded` (a later "
            "notification of the same incident was sent or is being sent to this "
            "destination).",
            **{
                code.value: (
                    f"Delivery 41 is not sent again. {RetryRefused.MESSAGES[code]}",
                    code.value,
                )
                for code in NotRetried
            },
        ),
        429: openapi.tenant_throttled(
            "Or the organization sent 60 deliveries again this clock hour: `limit` "
            "is `manual_retries_per_hour`.",
            retried_too_often_this_hour={
                "detail": openapi.THROTTLED_TEXT,
                "limit": "manual_retries_per_hour",
            },
        ),
        503: openapi.error(
            "The retries cannot be counted right now. Try again after `Retry-After` "
            "seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
        ),
    },
    examples=[
        OpenApiExample(
            "Sent again", response_only=True, value={"id": 41, "status": "pending"}
        )
    ],
)
