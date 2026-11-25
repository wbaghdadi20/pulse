"""The OpenAPI description of /t/<slug>/monitors/... and the status API."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from core.pagination import DefaultPagination
from orgs.openapi import SAME_404, SLUG, TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import (
    UPTIME_WINDOWS_DAYS,
    CheckResultSerializer,
    IncidentSerializer,
    MonitorAfterPageSerializer,
    MonitorPageSerializer,
    MonitorSerializer,
    StatusPageSerializer,
    UptimeSerializer,
)

MONITOR_NOT_FOUND = openapi.error(
    f"{SAME_404} Or no such monitor, or it is assigned to another member: both "
    "answer the same.",
    no_organization="Not found.",
    no_monitor="Monitor 5 not found.",
)
MONITOR_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The monitor's id.",
    examples=[OpenApiExample("5", value=5)],
)
# What every /t/<slug>/monitors/<id>/ operation adds.
MONITOR_PARAMETERS = [*TENANT_PARAMETERS, MONITOR_ID]
MONITOR_ERRORS = {**openapi.TOKEN_ERRORS, 404: MONITOR_NOT_FOUND}

SHOP = {
    "id": 5,
    "name": "shop",
    "url": "https://shop.acme.example/health",
    "method": "GET",
    "expected_status": 200,
    "timeout_s": 5,
    "interval_s": 60,
    # With the default thresholds, 3 and 2.
    "time_to_detect_s": 180,
    "time_to_resolve_s": 120,
    "assertions": None,
    "is_public": True,
    "created_at": "2026-11-25T09:00:00Z",
    "last_checked_at": "2026-11-25T09:41:00Z",
    "next_check_at": "2026-11-25T09:42:00Z",
    "maintenance_until": None,
    "latest_check": {
        "checked_at": "2026-11-25T09:41:00Z",
        "ok": True,
        "status_code": 200,
        "latency_ms": 84,
        "error_type": None,
    },
}
NEW_SHOP = {
    "name": "shop",
    "url": "https://shop.acme.example/health",
    "timeout_s": 5,
    "interval_s": 60,
    "is_public": True,
}

FIELD_ERRORS = openapi.field_errors(
    "A field is refused. Every field refused on its own is named at once; "
    "`timeout_s` is compared with `interval_s` only once both are valid.",
    interval_above_a_day={
        "interval_s": ["Ensure this value is less than or equal to 86400."]
    },
    timeout_not_below_interval={"timeout_s": ["Must be less than interval_s (20 s)."]},
    maintenance_in_the_past={
        "maintenance_until": [
            "Must be in the future. Send null to end maintenance now."
        ]
    },
    private_address={
        "url": [
            "This host is on a private or internal address, which Pulse does not check."
        ]
    },
)
NAME_TAKEN = openapi.error(
    "Another monitor of the organization has this name, whoever it is assigned to.",
    name_taken='A monitor named "shop" already exists.',
)

LIMIT = OpenApiParameter(
    "limit",
    int,
    default=DefaultPagination.default_limit,
    description=(
        f"Monitors per page, {DefaultPagination.default_limit} unless given. "
        f"Above {DefaultPagination.max_limit} counts as {DefaultPagination.max_limit}; "
        f"0, a negative number or not a number counts as "
        f"{DefaultPagination.default_limit}."
    ),
)
OFFSET = OpenApiParameter(
    "offset",
    {"type": "integer", "minimum": 0},
    description="How many to skip, by id. Not a number counts as 0.",
)
AFTER = OpenApiParameter(
    "after",
    {"type": "integer", "minimum": 0},
    description=(
        "The page after this monitor id: `0` for the first. Answers `next` and "
        "`results` only, without `count`. Better for long lists: nothing is counted, "
        "and a monitor deleted between two pages makes no other one skipped. "
        "With `after`, `offset` is ignored."
    ),
)
MONITOR_PAGE = PolymorphicProxySerializer(
    component_name="MonitorListPage",
    serializers=[MonitorPageSerializer, MonitorAfterPageSerializer],
    resource_type_field_name=None,
)

monitors_list = extend_schema(
    operation_id="monitors_list",
    summary="List your monitors",
    description=(
        "The monitors assigned to you in this organization, by id, each with its "
        "latest check. Two kinds of page: without `after` (`limit` and `offset`, "
        "or nothing) the answer has `count`, `next`, `previous` and `results`; "
        "with `after`, only `next` and `results`. Follow `next` until it is null."
    ),
    tags=["monitors"],
    parameters=[*TENANT_PARAMETERS, LIMIT, OFFSET, AFTER],
    responses={
        200: MONITOR_PAGE,
        400: openapi.field_errors(
            "`after` is not a number of 0 or more.",
            bad_after={
                "after": ["Must be the id of the last row seen, or 0 to start."]
            },
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "limit and offset",
            response_only=True,
            value={
                "count": 1,
                "next": None,
                "previous": None,
                "results": [SHOP],
            },
        ),
        OpenApiExample(
            "after",
            response_only=True,
            value={
                "next": "https://pulse.example/t/acme/monitors/?after=5",
                "results": [SHOP],
            },
        ),
    ],
)

monitors_create = extend_schema(
    operation_id="monitors_create",
    summary="Create a monitor",
    description=(
        "Pulse checks it within about 10 seconds, then every `interval_s`. It is "
        "assigned to you. Its URL's host must not be on a private or internal "
        "address; a host that does not resolve yet is accepted."
    ),
    tags=["monitors"],
    parameters=TENANT_PARAMETERS,
    request=MonitorSerializer,
    responses={
        201: MonitorSerializer,
        400: FIELD_ERRORS,
        409: NAME_TAKEN,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample("shop", request_only=True, value=NEW_SHOP),
        OpenApiExample(
            "shop",
            response_only=True,
            status_codes=[201],
            value={**SHOP, "last_checked_at": None, "latest_check": None},
        ),
    ],
)

monitors_retrieve = extend_schema(
    operation_id="monitors_retrieve",
    summary="Get a monitor",
    description="One of your monitors, with its latest check.",
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    responses={200: MonitorSerializer, **MONITOR_ERRORS},
    examples=[OpenApiExample("shop", response_only=True, value=SHOP)],
)

monitors_partial_update = extend_schema(
    operation_id="monitors_partial_update",
    summary="Change a monitor",
    description=(
        "Changes the fields sent, the others stay. `timeout_s` must stay below "
        "`interval_s`, compared with the stored one when only one is sent.\n\n"
        "Around a deploy: before it, send `maintenance_until`, a time in the "
        "future (`2026-11-25T10:30:00Z`; a time without an offset is UTC). Checks "
        "go on and are recorded, but no incident opens or resolves and no alert "
        "is sent until then. After the deploy, send `null` to end it sooner."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=MonitorSerializer,
    responses={
        200: MonitorSerializer,
        400: FIELD_ERRORS,
        409: NAME_TAKEN,
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "check every 5 minutes", request_only=True, value={"interval_s": 300}
        ),
        OpenApiExample(
            "maintenance for a deploy",
            request_only=True,
            value={"maintenance_until": "2026-11-25T10:30:00Z"},
        ),
        OpenApiExample(
            "shop",
            response_only=True,
            status_codes=[200],
            value={
                **SHOP,
                "interval_s": 300,
                "time_to_detect_s": 900,
                "time_to_resolve_s": 600,
            },
        ),
    ],
)

monitors_destroy = extend_schema(
    operation_id="monitors_destroy",
    summary="Delete a monitor",
    description="The monitor, its checks, incidents and alerts. It cannot be undone.",
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    responses={
        204: OpenApiResponse(description="Deleted. No body."),
        **MONITOR_ERRORS,
    },
)

monitors_check = extend_schema(
    operation_id="monitors_check",
    summary="Check a monitor now",
    description=(
        "Calls the monitor's URL once, records the result like a scheduled check "
        "and answers it. Always 200 once the monitor is found: a target that is "
        "down is a result, with `ok` false and the reason in `error_type`. Takes up "
        "to `timeout_s` seconds. No request body."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=None,
    responses={200: CheckResultSerializer, **MONITOR_ERRORS},
    examples=[
        OpenApiExample(
            "up",
            response_only=True,
            status_codes=[200],
            value={
                "ok": True,
                "status_code": 200,
                "latency_ms": 84,
                "error_type": None,
            },
        ),
        OpenApiExample(
            "down",
            response_only=True,
            status_codes=[200],
            value={
                "ok": False,
                "status_code": None,
                "latency_ms": 5003,
                "error_type": "timeout",
            },
        ),
    ],
)

monitors_uptime = extend_schema(
    operation_id="monitors_uptime",
    summary="A monitor's uptime",
    description=(
        "The share of checks that passed and the 95th percentile of their latency, "
        "over the last 7, 30 or 90 days. With no check in that time, both are null."
    ),
    tags=["monitors"],
    parameters=[
        *MONITOR_PARAMETERS,
        OpenApiParameter(
            "days",
            int,
            enum=UPTIME_WINDOWS_DAYS,
            default=7,
            description="The window: 7, 30 or 90 days, 7 unless given.",
        ),
    ],
    responses={
        200: UptimeSerializer,
        400: openapi.field_errors(
            "`days` is not 7, 30 or 90.",
            other_days={"days": ['"14" is not a valid choice.']},
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "30 days",
            response_only=True,
            status_codes=[200],
            value={
                "days": 30,
                "uptime_percent": 99.95,
                "p95_latency_ms": 212,
                "checks": 43200,
            },
        ),
    ],
)

monitors_incidents_create = extend_schema(
    operation_id="monitors_incidents_create",
    summary="Open an incident by hand",
    description=(
        "For an outage Pulse cannot see, such as a planned one; the body may be "
        "empty. It is resolved like any other, once checks pass again (two in a "
        "row unless the server is set otherwise), and its alerts go out the same "
        "way. No call resolves it by hand. During maintenance it is opened all the "
        "same, and stays open, the monitor `down` on the status page, until "
        "maintenance has ended and checks pass."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=IncidentSerializer,
    responses={
        201: IncidentSerializer,
        400: openapi.field_errors(
            "`cause` is longer than 255 characters, or `kind` is not `availability`.",
            cause_too_long={
                "cause": ["Ensure this field has no more than 255 characters."]
            },
        ),
        409: openapi.error(
            "An incident of this kind is already open on this monitor.",
            already_open="Monitor 5 already has an open availability incident.",
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "planned", request_only=True, value={"cause": "database upgrade"}
        ),
        OpenApiExample(
            "planned",
            response_only=True,
            status_codes=[201],
            value={
                "id": 12,
                "monitor": 5,
                "kind": "availability",
                "opened_at": "2026-11-25T22:00:00Z",
                "resolved_at": None,
                "cause": "database upgrade",
            },
        ),
    ],
)


status_retrieve = extend_schema(
    operation_id="status_retrieve",
    summary="The public status page",
    description=(
        "Each public monitor's state, uptime and p95 latency over 90 days, and its "
        "latest incidents. Needs no token, and anyone may read it: a token sent "
        "along is not read. Not rate limited. Kept for up to 15 s, unless the server "
        "is set otherwise; an incident opened or resolved shows at once.\n\n"
        "Send the `ETag` of your copy back in `If-None-Match`: while nothing has "
        "changed the answer is a `304` with no body.\n\n"
        "A page on any website may read it from a browser: every answer carries "
        "`Access-Control-Allow-Origin: *` and `Access-Control-Expose-Headers: ETag`, "
        "whatever the `Origin`. Never with credentials."
    ),
    tags=["status"],
    auth=[],
    parameters=[
        OpenApiParameter(
            "slug",
            SLUG.type,
            OpenApiParameter.PATH,
            description=(
                "The organization's slug. Anyone may read an existing "
                "organization's status; one that does not exist answers 404."
            ),
            examples=SLUG.examples,
        ),
        OpenApiParameter(
            "If-None-Match",
            str,
            OpenApiParameter.HEADER,
            description="The `ETag` of the copy you have.",
        ),
        openapi.response_header(
            "ETag", "Weak: changes when what the page says changes.", 200, 304
        ),
        openapi.response_header(
            "Cache-Control", "`no-cache`: a copy is checked with Pulse first.", 200, 304
        ),
        openapi.response_header(
            "Access-Control-Allow-Origin", "`*`: any website may read it.", 200, 304
        ),
        openapi.response_header(
            "Access-Control-Expose-Headers", "`ETag`: a script may read it.", 200, 304
        ),
    ],
    responses={
        200: StatusPageSerializer,
        304: OpenApiResponse(description="Your copy is current. No body."),
        404: openapi.error("No such organization.", not_found="Not found."),
    },
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value={
                "generated_at": "2026-11-25T09:41:07Z",
                "window_days": 90,
                "monitors": [
                    {
                        "id": 5,
                        "name": "shop",
                        "state": "up",
                        "uptime_percent": 99.95,
                        "p95_latency_ms": 212,
                        "incidents": [
                            {
                                "id": 12,
                                "kind": "availability",
                                "cause": "database upgrade",
                                "opened_at": "2026-11-20T22:00:00Z",
                                "resolved_at": "2026-11-20T22:14:00Z",
                            }
                        ],
                    }
                ],
            },
        ),
    ],
)
