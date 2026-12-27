"""What every operation of the OpenAPI schema shares: the error answers in Pulse's
shapes, the token's errors and headers, and the generator. Each app's openapi.py
documents its own views with these. Why: docs/adr/0028."""

import json
import re
from typing import Any

from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.settings import spectacular_settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)
from rest_framework import serializers

from .pagination import DefaultPagination
from .serializers import (
    BackupsCopiesAnswerSerializer,
    BackupsSerializer,
    HealthSerializer,
    PipelineSerializer,
    PipelineSignalsAnswerSerializer,
    ReadySerializer,
)


class PulseSchemaGenerator(SchemaGenerator):
    """SERVE_URLCONF for `manage.py spectacular` too, so the command and /schema
    describe the same routes: the public ones, and the tenant ones under /t/{slug}/."""

    def __init__(self, *args: Any, urlconf: Any = None, **kwargs: Any) -> None:
        super().__init__(  # type: ignore[no-untyped-call]  # through super(), not excluded
            *args, urlconf=urlconf or spectacular_settings.SERVE_URLCONF, **kwargs
        )


class ErrorSerializer(serializers.Serializer[Any]):
    """Every error but a 400."""

    detail = serializers.CharField()


class CodedErrorSerializer(serializers.Serializer[Any]):
    """A refusal a client can act on: `code` says which."""

    detail = serializers.CharField()
    code = serializers.CharField(help_text="What to do about it, for a program.")


class LimitReachedSerializer(serializers.Serializer[Any]):
    """A limit of the organization is reached: which, and its value."""

    detail = serializers.CharField()
    code = serializers.CharField(help_text="`limit_reached`.")
    limit = serializers.CharField(help_text="The limit's name.")
    value = serializers.IntegerField(help_text="The organization's limit.")


class LimitThrottledSerializer(serializers.Serializer[Any]):
    """Over a limit of the organization's: which one."""

    detail = serializers.CharField()
    limit = serializers.CharField(
        help_text="`api_key_requests_per_minute`: this key's own; "
        "`organization_requests_per_minute`: every key of the organization's "
        "together; `invite_resends_per_hour`: the resends of one invite; "
        "`destination_pings_per_minute`, `destination_pings_per_hour`: the tests "
        "of one destination; `manual_retries_per_hour`: the deliveries sent again "
        "by hand; `checks_now_at_once`: another check now is still running; "
        "`slow_lookups_at_once`: a host that answers slowly, while Pulse is busy; "
        "`lookup_seconds_per_minute`: the time spent looking up hosts; "
        "`long_reports_at_once`: a reliability report that takes long, while Pulse is "
        "busy."
    )


class FieldErrorsSerializer(serializers.Serializer[Any]):
    """A 400: {"<field>": ["<message>", ...]}, one list per field refused; an object
    of the same shape for a field that takes one."""


class FieldErrorsExtension(OpenApiSerializerExtension):
    """A serializer has fixed fields; a 400's keys are the fields that were refused."""

    target_class = FieldErrorsSerializer

    def map_serializer(self, auto_schema: AutoSchema, direction: Any) -> Any:
        messages = {"type": "array", "items": {"type": "string"}}
        by_position = {"type": "object", "additionalProperties": messages}
        return {
            "type": "object",
            "description": "One list of messages per field that was refused, or an "
            "object for a field that takes one.",
            "additionalProperties": {
                "anyOf": [
                    messages,
                    {
                        "type": "object",
                        "description": "The same, per key; a list's messages by "
                        "position.",
                        "additionalProperties": {"anyOf": [messages, by_position]},
                    },
                ]
            },
        }

    def get_name(self, auto_schema: AutoSchema, direction: Any) -> str:
        return "FieldErrors"


def examples(**values: Any) -> list[OpenApiExample]:
    """One example per value, named by its keyword: no_token is "no token"."""
    return [
        OpenApiExample(name.replace("_", " "), value=value)
        for name, value in values.items()
    ]


def field_errors(description: str, **values: dict[str, Any]) -> OpenApiResponse:
    """A 400, with a named example for each value."""
    return OpenApiResponse(FieldErrorsSerializer, description, examples(**values))


def error(description: str, **details: str) -> OpenApiResponse:
    """Any other error, {"detail": ...}, with a named example for each detail."""
    values = {name: {"detail": detail} for name, detail in details.items()}
    return OpenApiResponse(ErrorSerializer, description, examples(**values))


def coded_error(description: str, **values: tuple[str, str]) -> OpenApiResponse:
    bodies = {name: {"detail": d, "code": c} for name, (d, c) in values.items()}
    return OpenApiResponse(CodedErrorSerializer, description, examples(**bodies))


def responses_by_status(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: each operation's answers in the order of their status."""
    for operations in result["paths"].values():
        for operation in operations.values():
            operation["responses"] = dict(sorted(operation["responses"].items()))
    return result


# The refusals orgs.policy adds to every role's (docs/adr/0056-mfa.md).
MFA_REQUIRED = ("Confirm with a code: POST /reauth.", "mfa_required")
MFA_ENROLLMENT_REQUIRED = (
    "Set up a second factor first: POST /me/mfa.",
    "mfa_enrollment_required",
)
FACTOR_REFUSED_TEXT = (
    " An owner or admin acts only from a session that proved their second factor: "
    "`mfa_required` until it does (`POST /reauth` with a code), "
    "`mfa_enrollment_required` while they have none (`POST /me/mfa`)."
)


def factor_refusals(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: every operation whose 403 can say `role_not_allowed`
    can also say why an owner or admin is refused: orgs.policy asks both at once."""
    for operations in result["paths"].values():
        for operation in operations.values():
            refused = operation["responses"].get("403", {})
            content = refused.get("content", {}).get("application/json", {})
            found = content.get("examples", {})
            if "RoleNotAllowed" not in found:
                continue
            for name, (detail, code) in {
                "MfaRequired": MFA_REQUIRED,
                "MfaEnrollmentRequired": MFA_ENROLLMENT_REQUIRED,
            }.items():
                found[name] = {
                    "value": {"detail": detail, "code": code},
                    "summary": code.replace("_", " "),
                }
            refused["description"] = refused["description"] + FACTOR_REFUSED_TEXT
    return result


def overlapping_shapes_any_of(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: a oneOf with no discriminator becomes anyOf. Its shapes
    may overlap (a limit/offset page has every field an `after` page has), and
    oneOf would call an answer that fits both invalid."""
    for schema in result.get("components", {}).get("schemas", {}).values():
        if "oneOf" in schema and "discriminator" not in schema:
            schema["anyOf"] = schema.pop("oneOf")
    return result


def answer_fields_required(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: every field of a model that answers refer to is
    required, since Pulse always sends it (null when it has no value).
    drf-spectacular leaves out the ones with a model default. A component that
    lists fields an answer may leave out (SOMETIMES_ABSENT) keeps them optional."""
    schemas = result.get("components", {}).get("schemas", {})
    answers = [
        answer
        for operations in result["paths"].values()
        for operation in operations.values()
        for answer in operation["responses"].values()
    ]
    for name in _referred_to(answers, schemas):
        if "properties" in schemas[name]:
            absent = set(schemas[name].pop(SOMETIMES_ABSENT, []))
            schemas[name]["required"] = sorted(
                set(schemas[name]["properties"]) - absent
            )
    return result


# An extension a serializer sets with extend_schema_serializer(extensions=...): the
# fields some of its answers leave out.
SOMETIMES_ABSENT = "x-sometimes-absent"


def _referred_to(nodes: Any, schemas: dict[str, Any]) -> set[str]:
    """The components these nodes refer to, and the ones those refer to."""
    found: set[str] = set()
    todo = [nodes]
    while todo:
        text = json.dumps(todo.pop(), default=str)
        for name in re.findall(r'"#/components/schemas/(\w+)"', text):
            if name not in found:
                found.add(name)
                todo.append(schemas[name])
    return found


def unused_components_removed(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """POSTPROCESSING_HOOKS: no component that nothing refers to, such as the request
    form of a read-only nested serializer."""
    schemas = result.get("components", {}).get("schemas", {})
    while True:
        text = json.dumps([result["paths"], schemas], default=str)
        unused = [name for name in schemas if f'/schemas/{name}"' not in text]
        if not unused:
            return result
        for name in unused:
            del schemas[name]


UNAUTHORIZED = error(
    "No token, an invalid or expired one, or one whose session has ended.",
    no_token="Authentication credentials were not provided.",
    bad_token="Invalid or expired token.",
)
THROTTLED = error(
    "Over the rate limit. `Retry-After` says in how many seconds to try again.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)
THROTTLED_TEXT = "Request was throttled. Expected available in 42 seconds."


# Inside an organization an API key is counted per key and per organization, and its
# 429 names the limit; a person's, and a key's from an address over its failures,
# do not.
def tenant_throttled(more: str = "", **more_examples: Any) -> OpenApiResponse:
    """The 429 of a route inside an organization; `more` for a route's own limit."""
    return OpenApiResponse(
        PolymorphicProxySerializer(
            component_name="Throttled",
            serializers=[ErrorSerializer, LimitThrottledSerializer],
            resource_type_field_name=None,
        ),
        "Over a rate limit. `Retry-After` says in how many seconds to try again. A "
        "person is counted per address. An API key is counted per key and per "
        "organization, and `limit` names the one reached; an address that sent more "
        "than 10 wrong keys this minute gets this answer without `limit` for any "
        f"key.{' ' + more if more else ''}",
        examples(
            throttled={"detail": THROTTLED_TEXT},
            key_over_its_limit={
                "detail": THROTTLED_TEXT,
                "limit": "api_key_requests_per_minute",
            },
            organization_over_its_limit={
                "detail": THROTTLED_TEXT,
                "limit": "organization_requests_per_minute",
            },
            **more_examples,
        ),
    )


TENANT_THROTTLED = tenant_throttled()
# The answers of a route that looks up a URL's host (core/lookups.py).
LOOKUP_ERRORS = {
    429: tenant_throttled(
        "Or looking up the host of `url` had to stop: Pulse is busy with slow ones "
        "(`slow_lookups_at_once`), or your lookups, or your organization's together, "
        "took all their time this minute (`lookup_seconds_per_minute`). Nothing is "
        "saved.",
        slow_lookup_while_busy={
            "detail": "Request was throttled. Expected available in 5 seconds.",
            "limit": "slow_lookups_at_once",
        },
        lookups_out_of_time={
            "detail": THROTTLED_TEXT,
            "limit": "lookup_seconds_per_minute",
        },
    ),
    503: error(
        "The time of lookups cannot be counted right now. Nothing is saved: try again "
        "after `Retry-After` seconds.",
        unavailable="Rate limits cannot be counted right now; try again shortly.",
    ),
}
TENANT_UNAUTHORIZED = error(
    "No token, an invalid or expired one, or one whose session has ended; or an API "
    "key that is unknown here, revoked, expired or mistyped: each answers the same.",
    no_token="Authentication credentials were not provided.",
    bad_token="Invalid or expired token.",
)


def response_header(name: str, description: str, *statuses: int) -> OpenApiParameter:
    """A header an answer carries, on the statuses that send it."""
    return OpenApiParameter(
        name,
        str,
        OpenApiParameter.HEADER,
        description=description,
        response=list(statuses),
    )


WWW_AUTHENTICATE = response_header(
    "WWW-Authenticate", "`Bearer`: the scheme a token is sent with.", 401
)
RETRY_AFTER = OpenApiParameter(
    "Retry-After",
    int,
    OpenApiParameter.HEADER,
    description="Seconds to wait before trying again.",
    response=[429, 503],
)


def limit_parameter(
    rows: str, pages: type[DefaultPagination] = DefaultPagination
) -> OpenApiParameter:
    """`limit` of a list of `rows` ("Monitors") in `pages`."""
    default, most = pages.default_limit, pages.max_limit
    return OpenApiParameter(
        "limit",
        int,
        default=default,
        description=(
            f"{rows} per page, {default} unless given. Above {most} counts as "
            f"{most}; 0, a negative number or not a number counts as {default}."
        ),
    )


def offset_parameter(order: str) -> OpenApiParameter:
    """`offset` of a DefaultPagination list in this `order` ("by id")."""
    return OpenApiParameter(
        "offset",
        {"type": "integer", "minimum": 0},
        description=f"How many to skip, {order}. Not a number counts as 0.",
    )


# What every operation that needs a token adds. orgs/openapi.py adds the slug and
# the 404 of every /t/<slug>/ operation.
TOKEN_PARAMETERS = [WWW_AUTHENTICATE, RETRY_AFTER]
TOKEN_ERRORS = {401: UNAUTHORIZED, 429: THROTTLED}
# Under /t/<slug>/, where an API key is taken too.
TENANT_TOKEN_ERRORS = {401: TENANT_UNAUTHORIZED, 429: TENANT_THROTTLED}

# The two 403s an action can answer: the caller's roles do not allow it, or it needs
# a password typed recently.
ROLE_NOT_ALLOWED = ("Your role does not allow this.", "role_not_allowed")
REAUTH_REQUIRED = ("Confirm your password.", "reauth_required")
REAUTH_REQUIRED_TEXT = (
    "This action needs your password typed in the last 5 minutes: at a login, or "
    "with `POST /reauth`, which answers a token that does. Once you have set up a "
    "second factor, a code of it typed for that token in the same 5 minutes too "
    "(one of a factor since replaced counts for nothing): send it "
    "with the password to `POST /reauth`. A token from `POST /token/refresh` never "
    "does. Confirm, then send the action again with the new token."
)


def role_refused(description: str) -> OpenApiResponse:
    return coded_error(description, role_not_allowed=ROLE_NOT_ALLOWED)


KEY_NOT_ALLOWED = ("An API key cannot do this.", "key_not_allowed")
KEY_REFUSED_TEXT = "An API key gets 403 `key_not_allowed`."


def key_refused(description: str, **values: tuple[str, str]) -> OpenApiResponse:
    """The 403 of an action no API key may do, whatever its role, with the action's
    own refusals: `role_not_allowed` unless `values` says otherwise."""
    refusals = values or {"role_not_allowed": ROLE_NOT_ALLOWED}
    return coded_error(
        f"{description} `key_not_allowed`: an API key never does this.",
        **refusals,
        key_not_allowed=KEY_NOT_ALLOWED,
    )


def limit_reached(description: str, limit: str, value: int) -> OpenApiResponse:
    detail = f"This organization has reached its limit of {value} for {limit}."
    body = {"detail": detail, "code": "limit_reached", "limit": limit, "value": value}
    return OpenApiResponse(
        LimitReachedSerializer, description, examples(limit_reached=body)
    )


# /health and /ready, the two endpoints of core itself.

health = extend_schema(
    operation_id="health",
    summary="Liveness: the process answers",
    description=(
        "200 while the process runs. It asks nothing of Postgres or Redis, so it "
        "stays 200 when they fail: for whatever restarts a dead process. Not rate "
        "limited."
    ),
    tags=["health"],
    auth=[],
    responses={200: HealthSerializer},
    examples=[OpenApiExample("up", response_only=True, value={"status": "ok"})],
)

ready = extend_schema(
    operation_id="ready",
    summary="Readiness: the process and what it needs answer",
    description=(
        "Asks Postgres and Redis. 200 when both answer; 503 otherwise, naming the "
        "one that failed, for whatever decides to send traffic. Each is given up "
        "on after 2 s unless the server is set otherwise. Not rate limited."
    ),
    tags=["health"],
    auth=[],
    responses={
        200: ReadySerializer,
        503: OpenApiResponse(ReadySerializer, "A dependency did not answer."),
    },
    examples=[
        OpenApiExample(
            "ready",
            response_only=True,
            status_codes=[200],
            value={"status": "ok", "checks": {"database": "ok", "redis": "ok"}},
        ),
        OpenApiExample(
            "Postgres down",
            response_only=True,
            status_codes=[503],
            value={
                "status": "unavailable",
                "checks": {"database": "failed", "redis": "ok"},
            },
        ),
    ],
)

PIPELINE_ANSWER = PolymorphicProxySerializer(
    component_name="PipelineAnswer",
    serializers=[PipelineSerializer, PipelineSignalsAnswerSerializer],
    resource_type_field_name=None,
)

ready_pipeline = extend_schema(
    operation_id="ready_pipeline",
    summary="Pipeline health: Pulse is doing its work",
    description=(
        "For whatever alerts, not for traffic (`/ready` is that). 200 when due checks "
        "are claimed (`scheduler`: none due for more than 60 s), the worker gets "
        "through them (`checking`: no check queued more than 120 s ago without one "
        "ending since), alerts leave (`delivering`: no deliveries overdue with "
        "none attempted for 5 minutes, and no relay, Slack or webhook "
        "receivers in 3 organizations unreachable) and Redis answers (`redis`); 503 otherwise. Without the "
        "metrics token the answer is the status alone; a wrong or malformed token "
        "gets the same answer as none, never a 401. Computed at most every 10 s per "
        "server process, each signal given up on after 2 s unless the server is set "
        "otherwise. Not rate limited, never cached by a proxy."
    ),
    tags=["health"],
    auth=[{"metricsToken": []}, {}],  # type: ignore[list-item]  # drf-spectacular takes requirement objects
    responses={
        200: PIPELINE_ANSWER,
        503: OpenApiResponse(PIPELINE_ANSWER, "A signal failed."),
    },
    examples=[
        OpenApiExample(
            "doing its work",
            response_only=True,
            status_codes=[200],
            value={"status": "ok"},
        ),
        OpenApiExample(
            "with the metrics token",
            response_only=True,
            status_codes=[200],
            value={
                "status": "ok",
                "signals": {
                    "redis": "ok",
                    "checking": "ok",
                    "scheduler": "ok",
                    "delivering": "ok",
                },
            },
        ),
        OpenApiExample(
            "a part failed",
            response_only=True,
            status_codes=[503],
            value={"status": "degraded"},
        ),
        OpenApiExample(
            "worker stopped, with the metrics token",
            response_only=True,
            status_codes=[503],
            value={
                "status": "degraded",
                "signals": {
                    "redis": "ok",
                    "checking": "failed",
                    "scheduler": "ok",
                    "delivering": "ok",
                },
            },
        ),
    ],
)

BACKUPS_ANSWER = PolymorphicProxySerializer(
    component_name="BackupsAnswer",
    serializers=[BackupsSerializer, BackupsCopiesAnswerSerializer],
    resource_type_field_name=None,
)

ready_backups = extend_schema(
    operation_id="ready_backups",
    summary="Backups: what was lost could be restored",
    description=(
        "For whatever alerts, apart from `/ready/pipeline`, so that a missing backup "
        "never hides a stopped worker. 200 when the last dump and its off-site copy "
        "were made in time and the latest of each did not fail; 503 otherwise, and "
        "also with no dump yet, or no off-site copy set up unless the server is set "
        "not to require one. It says that copies exist, not that they restore. "
        "Without the metrics token the answer is the status alone; a wrong or "
        "malformed token gets the same answer as none, never a 401. Asks neither "
        "Postgres nor Redis. Not rate limited, never cached by a proxy."
    ),
    tags=["health"],
    auth=[{"metricsToken": []}, {}],  # type: ignore[list-item]  # as ready_pipeline
    responses={
        200: BACKUPS_ANSWER,
        503: OpenApiResponse(BACKUPS_ANSWER, "A copy failed, is late or is missing."),
    },
    examples=[
        OpenApiExample(
            "copied",
            response_only=True,
            status_codes=[200],
            value={"status": "ok"},
        ),
        OpenApiExample(
            "no off-site copy, on a server set not to require one, with the metrics token",
            response_only=True,
            status_codes=[200],
            value={"status": "ok", "copies": {"dumps": "ok", "offsite": "off"}},
        ),
        OpenApiExample(
            "a copy failed",
            response_only=True,
            status_codes=[503],
            value={"status": "degraded"},
        ),
        OpenApiExample(
            "off-site copies fail, with the metrics token",
            response_only=True,
            status_codes=[503],
            value={
                "status": "degraded",
                "copies": {"dumps": "ok", "offsite": "failing"},
            },
        ),
        OpenApiExample(
            "an off-site copy whose settings are refused, with the metrics token",
            response_only=True,
            status_codes=[503],
            value={
                "status": "degraded",
                "copies": {"dumps": "ok", "offsite": "refused"},
            },
        ),
    ],
)

METRICS_EXAMPLE = """\
# HELP pulse_ready 1 while this signal of /ready/pipeline holds, else 0.
# TYPE pulse_ready gauge
pulse_ready{signal="redis"} 1
pulse_ready{signal="checking"} 1
# HELP pulse_check_lag_seconds The longest a monitor is past the time its next result was due.
# TYPE pulse_check_lag_seconds gauge
pulse_check_lag_seconds 3.412
# HELP pulse_deliveries Deliveries in this state, made in the last PULSE_DELIVERY_MAX_AGE_HOURS + 24 h.
# TYPE pulse_deliveries gauge
pulse_deliveries{state="pending"} 2
pulse_deliveries{state="failed"} 0
"""

metrics = extend_schema(
    operation_id="metrics",
    summary="Pulse in numbers, for Prometheus",
    description=(
        "For the operator: how late checks are, how long the queues are, which alerts "
        "and mail were not sent, whether Redis answers, the signals of "
        "`/ready/pipeline`, the last good backup and the database's size, in "
        "Prometheus text format 0.0.4. Totals over every organization: no label names "
        "one. A figure that cannot be read, or not within 10 s for all of them, is left "
        "out and the rest answers. Computed at most every 15 s per server process, "
        "sizes every 15 minutes, by one process at a time. Not rate limited, never "
        "cached by a proxy. Every metric: docs/HEALTH.md."
    ),
    tags=["health"],
    auth=[{"metricsToken": []}],  # type: ignore[list-item]  # as ready_pipeline
    responses={
        (200, "text/plain"): OpenApiResponse(
            OpenApiTypes.STR,
            "The metrics.",
            [OpenApiExample("some of the lines", value=METRICS_EXAMPLE)],
        ),
        401: error(
            "Not the metrics token.", no_token="Missing or wrong metrics token."
        ),
        404: error("No metrics token is set on the server.", not_set="Not found."),
        429: error(
            "Another process is computing them: `Retry-After` says when it has ended.",
            under_way="Request was throttled. Expected available in 10 seconds.",
        ),
    },
)
