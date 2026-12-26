"""The OpenAPI schema: every route in it, every operation fully described, and the
answers built as dicts shaped as their documentation says. That it has no warning and
equals docs/openapi.yaml is CI's step "API schema is current" (`make openapi`). The
routes that serve it: test_docs_routes.py."""

import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone
from drf_spectacular.drainage import GENERATOR_STATS
from jsonschema import Draft202012Validator

from accounts.models import User
from config.api_description import API_DESCRIPTION
from core.openapi import PulseSchemaGenerator
from monitors import services
from monitors.models import Incident
from orgs.limits import Limits
from orgs.openapi import SAME_404
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)

ROOT = Path(__file__).resolve().parent.parent.parent
COMMITTED = ROOT / "docs" / "openapi.yaml"

OPERATIONS = {
    ("get", "/health"): "health",
    ("get", "/ready"): "ready",
    ("get", "/ready/pipeline"): "ready_pipeline",
    ("post", "/signup"): "signup",
    ("post", "/login"): "login",
    ("post", "/login/mfa"): "login_mfa",
    ("post", "/token/refresh"): "token_refresh",
    ("post", "/reauth"): "reauth",
    ("post", "/password-reset"): "password_reset",
    ("post", "/password-reset/confirm"): "password_reset_confirm",
    ("post", "/logout"): "logout",
    ("post", "/logout/all"): "logout_all",
    ("get", "/me/sessions"): "me_sessions_list",
    ("delete", "/me/sessions/{session_id}"): "me_sessions_destroy",
    ("get", "/me/activity"): "me_activity_list",
    ("post", "/me/mfa"): "me_mfa_create",
    ("delete", "/me/mfa"): "me_mfa_destroy",
    ("post", "/me/mfa/confirm"): "me_mfa_confirm",
    ("post", "/me/mfa/recovery-codes"): "me_mfa_recovery_codes",
    ("get", "/me/organizations"): "me_organizations_list",
    ("post", "/me/organizations/{slug}/restore"): "me_organizations_restore",
    ("post", "/invites/accept"): "invites_accept",
    ("get", "/t/{slug}/"): "organization_retrieve",
    ("delete", "/t/{slug}/"): "organization_destroy",
    ("get", "/t/{slug}/invites/"): "invites_list",
    ("post", "/t/{slug}/invites/"): "invites_create",
    ("delete", "/t/{slug}/invites/{id}/"): "invites_destroy",
    ("post", "/t/{slug}/invites/{id}/resend/"): "invites_resend",
    ("get", "/t/{slug}/members/"): "members_list",
    ("patch", "/t/{slug}/members/{id}/"): "members_partial_update",
    ("post", "/t/{slug}/ownership/"): "ownership_create",
    ("get", "/t/{slug}/monitors/"): "monitors_list",
    ("post", "/t/{slug}/monitors/"): "monitors_create",
    ("get", "/t/{slug}/monitors/deleted/"): "monitors_deleted_list",
    ("get", "/t/{slug}/monitors/{id}/"): "monitors_retrieve",
    ("patch", "/t/{slug}/monitors/{id}/"): "monitors_partial_update",
    ("delete", "/t/{slug}/monitors/{id}/"): "monitors_destroy",
    ("put", "/t/{slug}/monitors/{id}/team/"): "monitors_team_update",
    ("put", "/t/{slug}/monitors/{id}/contact/"): "monitors_contact_update",
    ("delete", "/t/{slug}/monitors/{id}/contact/"): "monitors_contact_destroy",
    ("post", "/t/{slug}/monitors/{id}/check/"): "monitors_check",
    ("post", "/t/{slug}/monitors/{id}/restore/"): "monitors_restore",
    ("get", "/t/{slug}/monitors/{id}/uptime/"): "monitors_uptime",
    ("get", "/t/{slug}/monitors/{id}/breakdown/"): "monitors_breakdown",
    ("post", "/t/{slug}/monitors/{id}/incidents/"): "monitors_incidents_create",
    ("get", "/t/{slug}/monitors/{id}/alerts/"): "monitors_alerts_list",
    ("get", "/t/{slug}/monitors/{id}/routing/"): "monitors_routing_retrieve",
    ("get", "/t/{slug}/reliability/"): "reliability_report",
    ("get", "/t/{slug}/reliability/teams/"): "reliability_teams_list",
    ("get", "/t/{slug}/reliability/monitors/"): "reliability_monitors_list",
    ("get", "/t/{slug}/status"): "status_retrieve",
    ("get", "/t/{slug}/teams/"): "teams_list",
    ("post", "/t/{slug}/teams/"): "teams_create",
    ("get", "/t/{slug}/teams/{id}/"): "teams_retrieve",
    ("patch", "/t/{slug}/teams/{id}/"): "teams_partial_update",
    ("delete", "/t/{slug}/teams/{id}/"): "teams_destroy",
    ("post", "/t/{slug}/teams/{id}/members/"): "team_members_create",
    (
        "patch",
        "/t/{slug}/teams/{id}/members/{membership_id}/",
    ): "team_members_partial_update",
    ("delete", "/t/{slug}/teams/{id}/members/{membership_id}/"): "team_members_destroy",
    ("get", "/t/{slug}/api-keys/"): "api_keys_list",
    ("post", "/t/{slug}/api-keys/"): "api_keys_create",
    ("delete", "/t/{slug}/api-keys/{id}/"): "api_keys_destroy",
    ("get", "/t/{slug}/destinations/"): "destinations_list",
    ("post", "/t/{slug}/destinations/"): "destinations_create",
    ("get", "/t/{slug}/destinations/deleted/"): "destinations_deleted_list",
    ("get", "/t/{slug}/destinations/{id}/"): "destinations_retrieve",
    ("patch", "/t/{slug}/destinations/{id}/"): "destinations_partial_update",
    ("delete", "/t/{slug}/destinations/{id}/"): "destinations_destroy",
    ("post", "/t/{slug}/destinations/{id}/restore/"): "destinations_restore",
    ("post", "/t/{slug}/destinations/{id}/ping/"): "destinations_ping",
    ("get", "/t/{slug}/routes/"): "routes_list",
    ("post", "/t/{slug}/routes/"): "routes_create",
    ("get", "/t/{slug}/routes/{id}/"): "routes_retrieve",
    ("patch", "/t/{slug}/routes/{id}/"): "routes_partial_update",
    ("delete", "/t/{slug}/routes/{id}/"): "routes_destroy",
    ("put", "/t/{slug}/monitors/{id}/tags/{tag_id}/"): "monitors_tags_update",
    ("delete", "/t/{slug}/monitors/{id}/tags/{tag_id}/"): "monitors_tags_destroy",
    ("get", "/t/{slug}/tags/"): "tags_list",
    ("post", "/t/{slug}/tags/"): "tags_create",
    ("patch", "/t/{slug}/tags/{id}/"): "tags_partial_update",
    ("delete", "/t/{slug}/tags/{id}/"): "tags_destroy",
    ("get", "/t/{slug}/deliveries/"): "deliveries_list",
    ("get", "/t/{slug}/deliveries/{id}/"): "deliveries_retrieve",
    ("post", "/t/{slug}/deliveries/{id}/retry/"): "deliveries_retry",
}
# The errors each operation can answer, and nothing else: 405, 415 and 500 are in
# the schema's description, once.
ERRORS = {
    "health": set(),
    "ready": {"503"},
    "ready_pipeline": {"503"},
    "signup": {"400", "403", "409", "429", "503"},
    "login": {"400", "401", "429", "503"},
    "login_mfa": {"400", "401", "429", "503"},
    "token_refresh": {"400", "401", "429"},
    "logout": {"401", "429"},
    "reauth": {"400", "401", "403", "429", "503"},
    "password_reset": {"400", "404", "503"},
    "password_reset_confirm": {"400", "404", "429", "503"},
    "logout_all": {"401", "403", "429"},
    "me_sessions_list": {"401", "429"},
    "me_sessions_destroy": {"401", "403", "404", "429"},
    "me_activity_list": {"401", "429"},
    "me_mfa_create": {"401", "403", "429"},
    "me_mfa_destroy": {"401", "403", "404", "409", "429"},
    "me_mfa_confirm": {"400", "401", "403", "404", "429", "503"},
    "me_mfa_recovery_codes": {"401", "403", "404", "429"},
    "me_organizations_list": {"401", "429"},
    "me_organizations_restore": {"401", "403", "404", "429"},
    "invites_accept": {"400", "401", "409", "429"},
    "organization_retrieve": {"401", "404", "429"},
    "organization_destroy": {"401", "403", "404", "429"},
    "invites_list": {"401", "403", "404", "429"},
    "invites_create": {"400", "401", "403", "404", "409", "429"},
    "invites_destroy": {"401", "403", "404", "429"},
    "invites_resend": {"401", "403", "404", "409", "429", "503"},
    "members_list": {"401", "403", "404", "429"},
    "members_partial_update": {"400", "401", "403", "404", "429"},
    "ownership_create": {"400", "401", "403", "404", "429"},
    "monitors_list": {"400", "401", "404", "429", "503"},
    "monitors_create": {"400", "401", "403", "404", "409", "429", "503"},
    "monitors_retrieve": {"401", "404", "429"},
    "monitors_deleted_list": {"401", "404", "429"},
    "monitors_restore": {"401", "403", "404", "409", "429"},
    "monitors_partial_update": {"400", "401", "403", "404", "409", "429", "503"},
    "monitors_destroy": {"401", "403", "404", "429"},
    "monitors_team_update": {"400", "401", "403", "404", "429"},
    "monitors_contact_update": {"400", "401", "403", "404", "429"},
    "monitors_contact_destroy": {"401", "403", "404", "429"},
    "monitors_check": {"401", "403", "404", "429"},
    "monitors_uptime": {"400", "401", "404", "429"},
    "monitors_breakdown": {"400", "401", "404", "429"},
    "monitors_incidents_create": {"400", "401", "403", "404", "409", "429"},
    "monitors_alerts_list": {"400", "401", "404", "429"},
    "monitors_routing_retrieve": {"401", "404", "429"},
    "reliability_report": {"400", "401", "404", "429", "503"},
    "reliability_teams_list": {"400", "401", "404", "429", "503"},
    "reliability_monitors_list": {"400", "401", "404", "429", "503"},
    "status_retrieve": {"404"},
    "teams_list": {"401", "404", "429"},
    "teams_create": {"400", "401", "403", "404", "409", "429"},
    "teams_retrieve": {"401", "404", "429"},
    "teams_partial_update": {"400", "401", "403", "404", "409", "429"},
    "teams_destroy": {"401", "403", "404", "409", "429"},
    "team_members_create": {"400", "401", "403", "404", "409", "429"},
    "team_members_partial_update": {"400", "401", "403", "404", "429"},
    "team_members_destroy": {"401", "403", "404", "429"},
    "api_keys_list": {"400", "401", "403", "404", "429"},
    "api_keys_create": {"400", "401", "403", "404", "409", "429"},
    "api_keys_destroy": {"401", "403", "404", "429"},
    "destinations_list": {"400", "401", "403", "404", "429"},
    "destinations_create": {"400", "401", "403", "404", "409", "429", "503"},
    "destinations_deleted_list": {"400", "401", "403", "404", "429"},
    "destinations_retrieve": {"401", "403", "404", "429"},
    "destinations_partial_update": {"400", "401", "403", "404", "409", "429", "503"},
    "destinations_destroy": {"400", "401", "403", "404", "409", "429"},
    "destinations_restore": {"401", "403", "404", "409", "429"},
    "destinations_ping": {"401", "403", "404", "409", "429", "503"},
    "routes_list": {"400", "401", "403", "404", "429"},
    "routes_create": {"400", "401", "403", "404", "409", "429"},
    "routes_retrieve": {"401", "403", "404", "429"},
    "routes_partial_update": {"400", "401", "403", "404", "429"},
    "routes_destroy": {"401", "403", "404", "429"},
    "monitors_tags_update": {"401", "403", "404", "409", "429"},
    "monitors_tags_destroy": {"401", "403", "404", "429"},
    "tags_list": {"400", "401", "404", "429"},
    "tags_create": {"400", "401", "403", "404", "409", "429"},
    "tags_partial_update": {"400", "401", "403", "404", "409", "429"},
    "tags_destroy": {"401", "403", "404", "409", "429"},
    "deliveries_list": {"400", "401", "403", "404", "429"},
    "deliveries_retrieve": {"401", "403", "404", "429"},
    "deliveries_retry": {"401", "403", "404", "409", "429", "503"},
}
# The operations no API key may do, whatever its role (orgs.policy.KEY_NEVER).
REFUSED_TO_KEYS = {
    "invites_list",
    "invites_create",
    "invites_destroy",
    "invites_resend",
    "members_list",
    "members_partial_update",
    "team_members_create",
    "team_members_partial_update",
    "team_members_destroy",
    "api_keys_list",
    "api_keys_create",
    "api_keys_destroy",
    "destinations_list",
    "destinations_create",
    "destinations_deleted_list",
    "destinations_retrieve",
    "destinations_partial_update",
    "destinations_destroy",
    "destinations_restore",
    "destinations_ping",
    "routes_list",
    "routes_create",
    "routes_retrieve",
    "routes_partial_update",
    "routes_destroy",
    "deliveries_list",
    "deliveries_retrieve",
    "deliveries_retry",
    "ownership_create",
    "organization_destroy",
}
# Refused to keys only for one way of calling them: naming a contact by id.
PARTLY_REFUSED_TO_KEYS = {"monitors_create", "monitors_contact_update"}
PUBLIC = {"health", "ready", "signup", "login", "token_refresh", "status_retrieve"}
PUBLIC |= {"ready_pipeline"}
PUBLIC |= {"password_reset", "password_reset_confirm", "login_mfa"}
TAGS = {
    "accounts",
    "organizations",
    "monitors",
    "teams",
    "api keys",
    "destinations",
    "routes",
    "tags",
    "deliveries",
    "status",
    "health",
}
# Not in the schema, and named in its description.
NOT_DOCUMENTED = {"status-live", "schema", "docs"}


def generate(urlconf: str | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = PulseSchemaGenerator(urlconf=urlconf).get_schema(
        public=True
    )
    return schema


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    return generate()


def operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method, path, operation)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
    ]


def resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["components"]["schemas"][node["$ref"].rsplit("/", 1)[1]]
    return node


# --- the warning CI's step fails on -------------------------------------------------


def test_a_view_without_extend_schema_is_a_warning_naming_it():
    GENERATOR_STATS.reset()
    with GENERATOR_STATS.silence():
        generate("tests.core.urls_undocumented")

    assert any("BareView" in message for message in GENERATOR_STATS._error_cache)
    GENERATOR_STATS.reset()


# --- every route, and nothing else --------------------------------------------------


def undocumented(urlconf: str, schema: dict[str, Any]) -> list[str]:
    """Each route of `urlconf` and method it allows that the schema lacks."""
    problems: list[str] = []

    def walk(patterns: list[Any], prefix: str) -> None:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns, prefix + str(entry.pattern))
                continue
            assert isinstance(entry, URLPattern)
            if entry.name in NOT_DOCUMENTED:
                continue
            route = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", prefix + str(entry.pattern))
            path = "/" + route.replace("{pk}", "{id}")
            view = getattr(entry.callback, "cls", None)
            if view is None:
                problems.append(f"{entry.name} ({path}): a view outside DRF")
                continue
            # HEAD and OPTIONS come with every view, named in the description.
            methods = {m.lower() for m in view().allowed_methods} - {"head", "options"}
            for method in sorted(methods - set(schema["paths"].get(path, {}))):
                problems.append(f"{entry.name}: {method.upper()} {path}")

    walk(get_resolver(urlconf).url_patterns, "")
    return problems


def test_every_public_and_tenant_route_is_in_the_schema(schema):
    assert undocumented("config.urls_schema", schema) == []
    assert {(m, p): op["operationId"] for m, p, op in operations(schema)} == OPERATIONS


def test_the_schema_urlconf_is_every_public_and_every_tenant_route():
    """config/urls_schema.py is only used to build the schema: it must not drift."""
    names = {
        entry.name
        for urlconf in ("config.urls_public", "config.urls")
        for entry in _patterns(urlconf)
    }

    assert {entry.name for entry in _patterns("config.urls_schema")} == names


def _patterns(urlconf: str) -> list[URLPattern]:
    found: list[URLPattern] = []

    def walk(patterns: list[Any]) -> None:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns)
            else:
                found.append(entry)

    walk(get_resolver(urlconf).url_patterns)
    return found


def test_a_route_missing_from_the_schema_fails_naming_it(schema):
    assert undocumented("tests.core.urls_undocumented", schema) == [
        "plain (/plain): a view outside DRF",
        "bare: GET /bare",
    ]


# --- every operation ----------------------------------------------------------------


def test_every_operation_has_a_summary_description_tags_and_an_example(schema):
    for method, path, operation in operations(schema):
        where = f"{method.upper()} {path}"
        assert operation.get("summary"), where
        assert operation.get("description"), where
        assert operation.get("tags") and set(operation["tags"]) <= TAGS, where
        bodies = [operation.get("requestBody", {})] + list(
            operation["responses"].values()
        )
        assert any(
            content.get("examples")
            for body in bodies
            for content in body.get("content", {}).values()
        ), f"{where}: no example"


# Their 202 has no body: the work runs in the worker.
QUEUED_WITHOUT_BODY = {"destinations_ping"}


def test_every_operation_has_its_success_body_and_exactly_its_errors(schema):
    for method, path, operation in operations(schema):
        where = f"{method.upper()} {path}"
        statuses = set(operation["responses"])
        success = {s for s in statuses if s < "400"} - {"304"}
        assert len(success) == 1, where
        (ok,) = success
        content = operation["responses"][ok].get("content")
        if ok == "204" or operation["operationId"] in QUEUED_WITHOUT_BODY:
            assert content is None, where
        else:
            assert content["application/json"]["schema"], where
        assert statuses - success - {"304"} == ERRORS[operation["operationId"]], where


# Their 409 says which rule with a `code`, as a 403 does.
CODED_CONFLICTS = {
    "me_mfa_destroy",
    "destinations_ping",
    "deliveries_retry",
    "tags_partial_update",
}
# Their 409 names the organization's limit reached; or that, or a name taken.
LIMITED = {"api_keys_create", "routes_create", "monitors_tags_update"}
LIMITED_OR_TAKEN = {"destinations_create", "destinations_restore"}
# What a change that asks for ?confirm=true would cut off.
NEEDS_CONFIRM = {
    "detail",
    "code",
    "count",
    "routes",
    "fallback_routes",
    "uncovered_monitors",
}
# Their 401 says what to do next with a `code`; /login's only for a second factor.
CODED_401 = {"login_mfa"}


def test_every_error_has_pulses_shape_and_an_example(schema):
    for method, path, operation in operations(schema):
        for status, answer in operation["responses"].items():
            if status < "400":
                continue
            where = f"{method.upper()} {path} {status}"
            content = answer["content"]["application/json"]
            body = resolve(schema, content["schema"])
            if status == "400":
                per_field = body["additionalProperties"]["anyOf"]
                assert [s["type"] for s in per_field] == ["array", "object"], where
            elif status == "403":
                assert set(body["properties"]) == {"detail", "code"}, where
            elif status == "409" and operation["operationId"] in LIMITED:
                assert set(body["properties"]) == {"detail", "code", "limit", "value"}
            elif status == "409" and operation["operationId"] in LIMITED_OR_TAKEN:
                shapes = [set(resolve(schema, s)["properties"]) for s in body["anyOf"]]
                assert shapes == [{"detail"}, {"detail", "code", "limit", "value"}]
            elif status == "409" and operation["operationId"] == "tags_create":
                shapes = [set(resolve(schema, s)["properties"]) for s in body["anyOf"]]
                assert shapes == [
                    {"detail", "code"},
                    {"detail", "code", "limit", "value"},
                ]
            elif status == "409" and operation["operationId"] == "tags_destroy":
                assert set(body["properties"]) == {"detail", "code", "routes"}, where
            elif status == "409" and operation["operationId"] == "destinations_destroy":
                assert set(body["properties"]) == NEEDS_CONFIRM, where
            elif (
                status == "409"
                and operation["operationId"] == "destinations_partial_update"
            ):
                shapes = [set(resolve(schema, s)["properties"]) for s in body["anyOf"]]
                assert shapes == [{"detail"}, NEEDS_CONFIRM], where
            elif status == "409" and operation["operationId"] in CODED_CONFLICTS:
                assert set(body["properties"]) == {"detail", "code"}, where
            elif status == "401" and operation["operationId"] in CODED_401:
                assert set(body["properties"]) == {"detail", "code"}, where
            elif status == "401" and operation["operationId"] == "login":
                assert set(body["properties"]) == {"detail", "code", "challenge"}
                assert body["required"] == ["detail"], where
            elif status == "429" and path.startswith("/t/{slug}/"):
                shapes = [set(resolve(schema, s)["properties"]) for s in body["anyOf"]]
                assert shapes == [{"detail"}, {"detail", "limit"}], where
            elif operation["operationId"] not in ("ready", "ready_pipeline"):
                assert set(body["properties"]) == {"detail"}, where
            assert content["examples"], where
            assert answer["description"], where


def test_token_operations_have_bearer_auth_and_a_401_and_public_ones_no_security(
    schema,
):
    for method, path, operation in operations(schema):
        where = f"{method.upper()} {path}"
        if operation["operationId"] == "ready_pipeline":
            assert operation["security"] == [{"metricsToken": []}, {}], where
            continue
        if operation["operationId"] in PUBLIC:
            assert not operation.get("security"), where
            continue
        keys_taken = path.startswith("/t/{slug}/")
        assert operation["security"] == (
            [{"bearerAuth": []}, {"apiKeyAuth": []}]
            if keys_taken
            else [{"bearerAuth": []}]
        ), where
        unauthorized = operation["responses"]["401"]
        assert "WWW-Authenticate" in unauthorized["headers"], where
        assert "Retry-After" in operation["responses"]["429"]["headers"], where
        assert ("API key" in unauthorized["description"]) is keys_taken, where

    assert schema["components"]["securitySchemes"]["bearerAuth"] == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": "The `access_token` from `POST /login` or `POST /token/refresh`.",
    }
    assert schema["components"]["securitySchemes"]["apiKeyAuth"] == {
        "type": "http",
        "scheme": "bearer",
        "description": "An API key from `POST /t/<slug>/api-keys/`. Accepted under "
        "`/t/<slug>/` only.",
    }


def test_the_operations_refused_to_keys_say_so_and_no_other_does(schema):
    for method, path, operation in operations(schema):
        where = f"{method.upper()} {path}"
        refused = operation["operationId"] in REFUSED_TO_KEYS
        forbidden = operation["responses"].get("403", {})
        examples = forbidden.get("content", {}).get("application/json", {})
        codes = {e["value"]["code"] for e in examples.get("examples", {}).values()}
        partly = operation["operationId"] in PARTLY_REFUSED_TO_KEYS
        assert ("key_not_allowed" in codes) is (refused or partly), where
        assert (
            "An API key gets 403 `key_not_allowed`." in operation["description"]
        ) is (refused), where


# Asks the owner's factor, but answers anyone else the 404 of a slug that is not
# theirs to restore: no role_not_allowed (docs/adr/0061).
FACTOR_WITHOUT_A_ROLE_REFUSAL = {"me_organizations_restore"}


def test_every_change_in_an_organization_names_both_factor_refusals(schema):
    """orgs.policy refuses an unproven owner or admin wherever it asks for a role;
    every change inside an organization is such a place (docs/adr/0056-mfa.md)."""
    for method, path, operation in operations(schema):
        where = f"{method.upper()} {path}"
        forbidden = operation["responses"].get("403", {})
        examples = forbidden.get("content", {}).get("application/json", {})
        codes = {e["value"]["code"] for e in examples.get("examples", {}).values()}
        asks_a_role = "role_not_allowed" in codes
        if operation["operationId"] in FACTOR_WITHOUT_A_ROLE_REFUSAL:
            assert {"mfa_required", "mfa_enrollment_required"} <= codes, where
            assert not asks_a_role, where
            continue
        if path.startswith("/t/") and method in {"post", "put", "patch", "delete"}:
            assert asks_a_role, where
        assert ({"mfa_required", "mfa_enrollment_required"} <= codes) is (
            asks_a_role
        ), where


def test_every_tenant_operation_has_the_slug_and_the_same_404(schema):
    for method, path, operation in operations(schema):
        if not path.startswith("/t/{slug}/"):
            continue
        where = f"{method.upper()} {path}"
        (slug,) = [p for p in operation["parameters"] if p["name"] == "slug"]
        assert slug["in"] == "path" and slug["required"], where
        assert slug["schema"] == {
            "type": "string",
            "minLength": 3,
            "maxLength": 40,
            "pattern": "^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$",
        }, where
        if operation["operationId"] == "status_retrieve":
            continue  # public: only an unknown slug is a 404
        assert (
            "An organization that does not exist and one the caller is not a member "
            "of answer the same 404." in slug["description"]
        ), where
        assert operation["responses"]["404"]["description"].startswith(SAME_404), where
        for kind, example in (
            ("monitors", "Monitor 5"),
            ("teams", "Team 3"),
            ("invites", "Invite 7"),
            ("members", "Member 4"),
            ("api-keys", "API key 9"),
            ("destinations", "Destination 6"),
            ("routes", "Route 12"),
            ("tags", "Tag 4"),
        ):
            if path.startswith(f"/t/{{slug}}/{kind}/{{id}}/"):
                (pk,) = [p for p in operation["parameters"] if p["name"] == "id"]
                assert pk["schema"] == {"type": "integer"}, where
                examples = operation["responses"]["404"]["content"]["application/json"]
                details = {e["value"]["detail"] for e in examples["examples"].values()}
                expected = {"Not found.", f"{example} not found."}
                if "{tag_id}" in path:
                    expected.add("Tag 4 not found.")
                if "{membership_id}" in path:
                    expected.add("Membership 14 is not in team 3.")
                assert details == expected, where


def test_a_role_change_requires_its_role_though_it_is_a_patch(schema):
    operation = schema["paths"]["/t/{slug}/members/{id}/"]["patch"]
    body = operation["requestBody"]

    assert body["required"] is True
    assert resolve(schema, body["content"]["application/json"]["schema"])[
        "required"
    ] == ["role"]


def test_each_role_field_has_its_own_enum_by_name(schema):
    """Two fields named `role`, two sets of values: each keeps the name it has."""
    components = schema["components"]["schemas"]

    assert components["RoleEnum"]["enum"] == ["owner", "admin", "member"]
    assert components["TeamRoleEnum"]["enum"] == ["lead", "member"]
    assert components["AdminOrMemberEnum"]["enum"] == ["admin", "member"]


def test_both_outcome_fields_share_the_enum_of_its_decided_name(schema):
    components = schema["components"]["schemas"]

    assert components["CheckOutcomeEnum"]["enum"] == [
        "up",
        "degraded",
        "down",
        "invalid",
    ]
    for component in ("LatestCheck", "CheckResult"):
        outcome = components[component]["properties"]["outcome"]
        assert outcome["allOf"] == [
            {"$ref": "#/components/schemas/CheckOutcomeEnum"}
        ], component


def test_the_status_state_and_the_threshold_source_have_their_enums(schema):
    components = schema["components"]["schemas"]

    assert components["StateEnum"]["enum"] == [
        "up",
        "degraded",
        "maintenance",
        "down",
        "unknown",
    ]
    assert components["ThresholdSourceEnum"]["enum"] == ["monitor", "team"]
    assert components["KindEnum"]["enum"] == ["availability", "latency"]


def test_the_monitor_fields_show_the_models_limits(schema):
    for component in ("Monitor", "MonitorRequest", "PatchedMonitorRequest"):
        fields = schema["components"]["schemas"][component]["properties"]
        assert (fields["interval_s"]["minimum"], fields["interval_s"]["maximum"]) == (
            10,
            86_400,
        ), component
        assert (fields["timeout_s"]["minimum"], fields["timeout_s"]["maximum"]) == (
            1,
            30,
        ), component
        assert fields["name"]["maxLength"] == 100, component
        threshold = fields["degraded_latency_ms"]
        assert (threshold["minimum"], threshold["maximum"]) == (1, 29_999), component
        assert threshold["nullable"] is True, component
    assert "id" not in schema["components"]["schemas"]["MonitorRequest"]["properties"]


def test_the_monitor_answer_documents_both_times_read_only(schema):
    components = schema["components"]["schemas"]
    answer = components["Monitor"]
    times = ["time_to_detect_s", "time_to_resolve_s"]

    for name in times:
        field = answer["properties"][name]
        assert (field["type"], field["readOnly"]) == ("integer", True), name
        assert "interval_s" in field["description"], name
        assert name in answer["required"], name
        for request in ("MonitorRequest", "PatchedMonitorRequest"):
            assert name not in components[request]["properties"], (request, name)


def test_the_monitor_list_documents_both_kinds_of_page(schema):
    operation = schema["paths"]["/t/{slug}/monitors/"]["get"]
    parameters = {p["name"]: p["schema"] for p in operation["parameters"]}
    page = operation["responses"]["200"]["content"]["application/json"]["schema"]
    kinds = resolve(schema, page)["anyOf"]

    assert parameters["limit"] == {"type": "integer", "default": 20}
    assert parameters["offset"]["minimum"] == parameters["after"]["minimum"] == 0
    assert [set(resolve(schema, kind)["properties"]) for kind in kinds] == [
        {"count", "next", "previous", "results"},
        {"next", "results"},
    ]


def test_the_status_api_documents_its_cache_and_cors_headers(schema):
    operation = schema["paths"]["/t/{slug}/status"]["get"]
    sent = {p["name"] for p in operation["parameters"] if p["in"] == "header"}
    expected = {
        "ETag",
        "Cache-Control",
        "Access-Control-Allow-Origin",
        "Access-Control-Expose-Headers",
    }

    assert sent == {"If-None-Match"}
    for status in ("200", "304"):
        assert set(operation["responses"][status]["headers"]) == expected
    assert "content" not in operation["responses"]["304"]


@pytest.mark.parametrize("path", ["/me/sessions", "/me/activity"])
def test_the_session_list_and_the_activity_document_no_store(schema, path):
    answer = schema["paths"][path]["get"]["responses"]["200"]

    assert "`no-store`" in answer["headers"]["Cache-Control"]["description"]


def test_the_examples_hold_made_up_values_only():
    text = COMMITTED.read_text()

    assert "eyJ..." in text
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}", text), "a real-looking token"
    hosts = set(re.findall(r"https?://([a-z0-9.-]+)", text))
    assert all(h.endswith((".example", ".example.com")) for h in hosts), hosts


# --- the answers built as dicts, against their documentation ------------------------


def fields(schema: dict[str, Any], node: dict[str, Any]) -> Any:
    """The documented shape: {field: its shape}, a list's item shape, or None. A
    nullable object is an allOf of its one schema."""
    node = resolve(schema, node)
    if len(node.get("allOf", [])) == 1:
        node = resolve(schema, node["allOf"][0])
    if "properties" in node:
        return {name: fields(schema, sub) for name, sub in node["properties"].items()}
    if node.get("type") == "array":
        return fields(schema, node["items"])
    return None


def shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: shape(sub) for name, sub in value.items()}
    if isinstance(value, list):
        return shape(value[0]) if value else None
    return None


def documented(schema: dict[str, Any], method: str, path: str, status: str) -> Any:
    answer = schema["paths"][path][method]["responses"][status]
    return fields(schema, answer["content"]["application/json"]["schema"])


@pytest.mark.django_db
def test_login_check_uptime_breakdown_status_health_and_ready_answer_as_documented(
    schema, anon, api, fake_check
):
    User.objects.create_user("owner@acme.example", password="a long passphrase")
    monitor = create_monitor(is_public=True)
    Incident.objects.create(
        monitor=monitor, cause="planned", resolved_at=timezone.now()
    )
    Incident.objects.create(monitor=monitor, cause="3 failed checks in a row")
    services.check_monitor(monitor)
    login = anon.post(
        "/login", {"email": "owner@acme.example", "password": "a long passphrase"}
    )
    check = api.post(f"/monitors/{monitor.pk}/check/")
    uptime = api.get(f"/monitors/{monitor.pk}/uptime/?days=30")
    breakdown = api.get(f"/monitors/{monitor.pk}/breakdown/?days=30&per=day")
    status = anon.get("/status")
    health = anon.get("/health")
    ready = anon.get("/ready")

    pairs = [
        (login, "post", "/login"),
        (check, "post", "/t/{slug}/monitors/{id}/check/"),
        (uptime, "get", "/t/{slug}/monitors/{id}/uptime/"),
        (breakdown, "get", "/t/{slug}/monitors/{id}/breakdown/"),
        (status, "get", "/t/{slug}/status"),
        (health, "get", "/health"),
        (ready, "get", "/ready"),
    ]
    for response, method, path in pairs:
        assert response.status_code == 200, path
        assert shape(response.json()) == documented(schema, method, path, "200"), path
    assert status.json()["monitors"][0]["incidents"], "the nested incident was compared"


# --- examples and real answers, validated against the schema ------------------------


def validator(schema: dict[str, Any], node: dict[str, Any]) -> Draft202012Validator:
    """A JSON Schema validator for one OpenAPI 3.0 schema: `nullable` becomes "or
    null", and the components become $defs."""

    def convert(value: Any) -> Any:
        if isinstance(value, list):
            return [convert(item) for item in value]
        if not isinstance(value, dict):
            return value
        out = {k: convert(v) for k, v in value.items() if k not in OPENAPI_ONLY}
        if "$ref" in out:
            out["$ref"] = out["$ref"].replace("#/components/schemas/", "#/$defs/")
        return {"anyOf": [out, {"type": "null"}]} if value.get("nullable") else out

    defs = {name: convert(s) for name, s in schema["components"]["schemas"].items()}
    return Draft202012Validator({**convert(node), "$defs": defs})


OPENAPI_ONLY = {"nullable", "readOnly", "writeOnly", "example"}


def test_every_example_is_valid_against_its_own_schema(schema):
    problems = []
    for method, path, operation in operations(schema):
        bodies = [("request", operation.get("requestBody", {}))] + list(
            operation["responses"].items()
        )
        for status, body in bodies:
            for content in body.get("content", {}).values():
                check = validator(schema, content["schema"])
                for name, example in content.get("examples", {}).items():
                    for error in check.iter_errors(example["value"]):
                        problems.append(
                            f"{method.upper()} {path} {status} {name}: {error.message}"
                        )

    assert problems == []


def answer_schema(schema: dict[str, Any], method: str, path: str, status: int) -> Any:
    answer = schema["paths"][path][method]["responses"][str(status)]
    return answer["content"]["application/json"]["schema"]


@pytest.mark.django_db
def test_real_answers_are_valid_against_the_schema(schema, anon, api, fake_check):
    """Success and error answers of every kind of operation, as Pulse sends them."""
    owner = User.objects.create_user("owner@acme.example", password="a long passphrase")
    team = create_team(people={membership_of(owner): TeamRole.LEAD})
    monitor = create_monitor(is_public=True, name="shop", team=team)
    Incident.objects.create(
        monitor=monitor, cause="planned", resolved_at=timezone.now()
    )
    one = "/t/{slug}/monitors/{id}/"
    reader = User.objects.create_user("reader@acme.example")
    reader_membership = membership_of(reader)  # in no team
    calls = [
        (
            anon.post("/login", {"email": "owner@acme.example", "password": "x"}),
            "post",
            "/login",
        ),
        (
            anon.post(
                "/login",
                {"email": "owner@acme.example", "password": "a long passphrase"},
            ),
            "post",
            "/login",
        ),
        (api.get("/me/organizations"), "get", "/me/organizations"),
        (api.get("/me/sessions"), "get", "/me/sessions"),
        (
            api.delete(f"/me/sessions/{uuid.uuid4()}"),
            "delete",
            "/me/sessions/{session_id}",
        ),
        (api.get("/"), "get", "/t/{slug}/"),
        (api.get("/monitors/"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?after=0"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?after=x"), "get", "/t/{slug}/monitors/"),
        (api.get(f"/monitors/?team={team.pk}"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?team=none&after=0"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?team=x"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?team=999999"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?in_maintenance=true"), "get", "/t/{slug}/monitors/"),
        (api.get("/monitors/?in_maintenance=x"), "get", "/t/{slug}/monitors/"),
        (anon.get("/monitors/"), "get", "/t/{slug}/monitors/"),
        (
            api.post("/monitors/", {**MONITOR_PAYLOAD, "name": "new"}, format="json"),
            "post",
            "/t/{slug}/monitors/",
        ),
        (
            api.post("/monitors/", {**MONITOR_PAYLOAD, "name": "shop"}, format="json"),
            "post",
            "/t/{slug}/monitors/",
        ),
        (
            api.post(
                "/monitors/", {**MONITOR_PAYLOAD, "interval_s": 86_401}, format="json"
            ),
            "post",
            "/t/{slug}/monitors/",
        ),
        (
            api.post(
                "/monitors/",
                {**MONITOR_PAYLOAD, "name": "in a team", "team_id": team.pk},
                format="json",
            ),
            "post",
            "/t/{slug}/monitors/",
        ),
        (
            api.post(
                "/monitors/", {**MONITOR_PAYLOAD, "team_id": 999_999}, format="json"
            ),
            "post",
            "/t/{slug}/monitors/",
        ),
        (api.get(f"/monitors/{monitor.pk}/"), "get", one),
        (api.get("/monitors/999999/"), "get", one),
        (
            api.patch(f"/monitors/{monitor.pk}/", {"interval_s": 60}, format="json"),
            "patch",
            one,
        ),
        (
            api.patch(
                f"/monitors/{monitor.pk}/",
                {"expected_status": {"classes": ["6xx"], "codes": [301, 102]}},
                format="json",
            ),
            "patch",
            one,
        ),
        (
            api.patch(f"/teams/{team.pk}/", {"degraded_latency_ms": 800}, "json"),
            "patch",
            "/t/{slug}/teams/{id}/",
        ),
        (
            api.patch(f"/teams/{team.pk}/", {"degraded_latency_ms": 0}, "json"),
            "patch",
            "/t/{slug}/teams/{id}/",
        ),
        (
            api.patch(f"/teams/{team.pk}/", {"availability_target": "99.9"}, "json"),
            "patch",
            "/t/{slug}/teams/{id}/",
        ),
        (
            api.patch(f"/monitors/{monitor.pk}/", {"availability_target": 100}, "json"),
            "patch",
            one,
        ),
        (
            api.patch(
                f"/monitors/{monitor.pk}/", {"availability_target": 99.9}, "json"
            ),
            "patch",
            one,
        ),
        (api.get(f"/monitors/{monitor.pk}/"), "get", one),
        (
            api.patch(
                f"/monitors/{monitor.pk}/", {"degraded_latency_ms": 9000}, "json"
            ),
            "patch",
            one,
        ),
        (client_for(reader).delete(f"/monitors/{monitor.pk}/"), "delete", one),
        (api.post(f"/monitors/{monitor.pk}/check/"), "post", one + "check/"),
        (api.get(f"/monitors/{monitor.pk}/uptime/?days=30"), "get", one + "uptime/"),
        (
            api.get(f"/monitors/{monitor.pk}/breakdown/?days=7&per=day"),
            "get",
            one + "breakdown/",
        ),
        (
            api.get(f"/monitors/{monitor.pk}/breakdown/?per=week"),
            "get",
            one + "breakdown/",
        ),
        (
            api.post(f"/monitors/{monitor.pk}/incidents/", {}, format="json"),
            "post",
            one + "incidents/",
        ),
        (
            api.post(f"/monitors/{monitor.pk}/incidents/", {}, format="json"),
            "post",
            one + "incidents/",
        ),
        (
            api.post(f"/monitors/{monitor.pk}/incidents/", {"kind": "latency"}, "json"),
            "post",
            one + "incidents/",
        ),
        (anon.get("/status"), "get", "/t/{slug}/status"),
        (api.get("/teams/"), "get", "/t/{slug}/teams/"),
        (anon.get("/teams/"), "get", "/t/{slug}/teams/"),
        (api.get(f"/teams/{team.pk}/"), "get", "/t/{slug}/teams/{id}/"),
        (api.get("/teams/999999/"), "get", "/t/{slug}/teams/{id}/"),
        (
            api.post(
                "/invites/", {"email": "new@acme.example", "role": "member"}, "json"
            ),
            "post",
            "/t/{slug}/invites/",
        ),
        (
            api.post("/invites/", {"email": "x", "role": "owner"}, "json"),
            "post",
            "/t/{slug}/invites/",
        ),
        (
            api.post(
                "/invites/", {"email": "reader@acme.example", "role": "member"}, "json"
            ),
            "post",
            "/t/{slug}/invites/",
        ),
        (client_for(reader).get("/invites/"), "get", "/t/{slug}/invites/"),
        (api.get("/invites/"), "get", "/t/{slug}/invites/"),
        (api.delete("/invites/999999/"), "delete", "/t/{slug}/invites/{id}/"),
        (
            api.post("/invites/999999/resend/"),
            "post",
            "/t/{slug}/invites/{id}/resend/",
        ),
        (api.get("/members/"), "get", "/t/{slug}/members/"),
        (client_for(reader).get("/members/"), "get", "/t/{slug}/members/"),
        (
            api.patch(f"/members/{reader_membership.pk}/", {"role": "admin"}, "json"),
            "patch",
            "/t/{slug}/members/{id}/",
        ),
        (
            api.patch(f"/members/{reader_membership.pk}/", {"role": "x"}, "json"),
            "patch",
            "/t/{slug}/members/{id}/",
        ),
        (
            api.patch("/members/999999/", {"role": "admin"}, "json"),
            "patch",
            "/t/{slug}/members/{id}/",
        ),
        (
            client_for(reader).post("/invites/accept", {"token": "x"}, "json"),
            "post",
            "/invites/accept",
        ),
        (
            anon.post(
                "/signup",
                {"email": "x@acme.example", "password": "p", "invite_token": "x"},
                "json",
            ),
            "post",
            "/signup",
        ),
        (anon.get("/health"), "get", "/health"),
        (anon.get("/ready"), "get", "/ready"),
    ]
    problems = []
    for response, method, path in calls:
        where = f"{method.upper()} {path} {response.status_code}"
        check = validator(
            schema, answer_schema(schema, method, path, response.status_code)
        )
        problems += [
            f"{where}: {e.message}" for e in check.iter_errors(response.json())
        ]

    assert problems == []
    assert {r.status_code for r, _, _ in calls} == {
        200,
        201,
        400,
        401,
        403,
        404,
        409,
    }


def test_the_description_states_the_default_limits_of_keys():
    """config/api_description.py is read with the settings, before orgs.limits can be
    imported: this holds its numbers to the defaults."""
    limits = Limits()

    assert f"limit of {limits.max_api_keys} for max_api_keys" in API_DESCRIPTION
    assert f"per key, {limits.api_key_requests_per_minute} a minute" in API_DESCRIPTION
    assert (
        f"together, {limits.organization_requests_per_minute} a minute"
        in API_DESCRIPTION.replace("\n", " ")
    )


def test_assertions_are_an_object_of_strings_wherever_a_monitor_is(schema):
    """What validate_assertions takes: a field whose type is lost still generates."""
    shown = {
        name: component["properties"]["assertions"]
        for name, component in schema["components"]["schemas"].items()
        if "assertions" in component.get("properties", {})
    }

    assert {"Monitor", "PatchedMonitorRequest"} <= shown.keys()
    for name, field in shown.items():
        assert field.get("type") == "object", name
        assert field["additionalProperties"] == {"type": "string"}, name
        assert (field["minProperties"], field["maxProperties"]) == (1, 20), name
