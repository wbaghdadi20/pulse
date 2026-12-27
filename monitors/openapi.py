"""The OpenAPI description of /t/<slug>/monitors/... and the status API."""

from typing import Any

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from core.pagination import ReportPagination
from orgs.openapi import SAME_404, SLUG, TENANT_ERRORS, TENANT_PARAMETERS

from .breakdown import STATUS_CLASSES
from .errors import DaysNotStoredYet, ReportTooSlow
from .models import Check
from .reliability import DEFAULT_DAYS, MONTHS_BACK, NOTES, WINDOWS_DAYS
from .serializers import (
    DAYS_OR_MONTH,
    NOT_A_TEAM_FILTER,
    PER_DAY,
    TEAM_FILTER,
    UPTIME_WINDOWS_DAYS,
    AlertPageSerializer,
    BreakdownSerializer,
    CheckResultSerializer,
    DeletedMonitorPageSerializer,
    IncidentDetailSerializer,
    IncidentPageSerializer,
    IncidentSerializer,
    MonitorAfterPageSerializer,
    MonitorContactSerializer,
    MonitorCreateSerializer,
    MonitorPageSerializer,
    MonitorSerializer,
    MonitorTeamSerializer,
    ReliabilityMonitorPageSerializer,
    ReliabilitySerializer,
    ReliabilityTeamPageSerializer,
    StatusPageSerializer,
    UptimeSerializer,
)
from .services import NO_CONTACT, NO_TEAM
from .validators import CREDENTIALS_REFUSED

MONITOR_NOT_FOUND = openapi.error(
    f"{SAME_404} Or no such monitor in this organization.",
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
MONITOR_ERRORS = {**openapi.TENANT_TOKEN_ERRORS, 404: MONITOR_NOT_FOUND}

SHOP = {
    "id": 5,
    "name": "shop",
    "url": "https://shop.acme.example/health",
    "team": None,
    "contact": {"id": 12, "email": "owner@acme.example"},
    "method": "GET",
    "expected_status": {"classes": ["2xx"], "codes": []},
    "degraded_latency_ms": None,
    "latency_threshold": None,
    "availability_target": None,
    "availability_target_from": None,
    "availability_target_in_force": None,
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
    "maintenance_started_at": None,
    "latest_check": {
        "checked_at": "2026-11-25T09:41:00Z",
        "outcome": "up",
        "ok": True,
        "status_code": 200,
        "latency_ms": 84,
        "error_type": None,
    },
    "state": "up",
    "stale": False,
}
NEW_SHOP = {
    "name": "shop",
    "url": "https://shop.acme.example/health",
    "team_id": None,
    "timeout_s": 5,
    "interval_s": 60,
    "is_public": True,
}
ERP_LOGIN = {
    "name": "erp-login",
    "url": "https://erp.acme.example/login",
    "team_id": 3,
    "expected_status": {"classes": ["2xx"], "codes": [301]},
    "degraded_latency_ms": None,
    "availability_target": "99.5",
    "timeout_s": 10,
    "interval_s": 60,
}

FIELD_ERROR_EXAMPLES: dict[str, dict[str, Any]] = {
    "interval_above_a_day": {
        "interval_s": ["Ensure this value is less than or equal to 86400."]
    },
    "timeout_not_below_interval": {
        "timeout_s": ["Must be less than interval_s (20 s)."]
    },
    "maintenance_in_the_past": {
        "maintenance_until": [
            "Must be in the future. Send null to end maintenance now."
        ]
    },
    "maintenance_too_far": {
        "maintenance_until": ["Maintenance can end at most 92 days from now."]
    },
    "threshold_not_below_timeout": {
        "degraded_latency_ms": ["Must be below timeout_s × 1000 (5000)."]
    },
    "target_out_of_range": {
        "availability_target": ["Ensure this value is less than or equal to 99.999."]
    },
    "private_address": {
        "url": [
            "This host is on a private or internal address, which Pulse does not check."
        ]
    },
    "credentials_in_url": {"url": [CREDENTIALS_REFUSED]},
    "expected_status_refused": {
        "expected_status": {
            "classes": {"0": ['"6xx" is not a valid choice.']},
            "codes": {"1": ["Ensure this value is less than or equal to 599."]},
        }
    },
    "expected_status_empty": {
        "expected_status": {"non_field_errors": ["Expect at least one class or code."]}
    },
}
FIELD_ERRORS = openapi.field_errors(
    "A field is refused. Every field refused on its own is named at once; "
    "`timeout_s` is compared with `interval_s`, and `degraded_latency_ms` with "
    "`timeout_s`, only once the fields are valid: the refusal is on "
    "`degraded_latency_ms`, also when it is `timeout_s` that was lowered.",
    **FIELD_ERROR_EXAMPLES,
)
UNKNOWN_TEAM = "No team of this organization has this id."
NOT_A_MEMBER = "Membership 14 is not an active member of this organization."
NO_MEMBER_WITH_EMAIL = "No active member of this organization has this email."
CREATE_ERRORS = openapi.field_errors(
    "A field is refused. Every field refused on its own is named at once; "
    "`timeout_s` is compared with `interval_s`, `degraded_latency_ms` with "
    "`timeout_s`, and `team_id` with the organization's teams, only once the "
    "others are valid.",
    no_team_id={"team_id": ["This field is required."]},
    unknown_team={"team_id": [UNKNOWN_TEAM]},
    not_a_member={"contact_id": [NOT_A_MEMBER]},
    **FIELD_ERROR_EXAMPLES,
)


# Who may, from the role table (orgs/policy.py, docs/adr/0035).
TEAM_OR_ABOVE = (
    "a lead or a member of the monitor's team, an admin or the owner; for a "
    "monitor in no team, an admin or the owner."
)
LEAD_OR_ABOVE = (
    "the lead of the monitor's team, an admin or the owner; for a monitor in no "
    "team, an admin or the owner."
)
NAME_TAKEN = openapi.error(
    "Another monitor of the organization has this name, whatever its team or contact.",
    name_taken='A monitor named "shop" already exists.',
)

TEAM = OpenApiParameter(
    "team",
    {"type": "string", "pattern": TEAM_FILTER},
    description=(
        "A team's id: that team's monitors only. `none`: the monitors in no team, "
        "the organization's own."
    ),
    examples=[
        OpenApiExample("a team", value="3"),
        OpenApiExample("in no team", value=NO_TEAM),
    ],
)
CONTACT = OpenApiParameter(
    "contact",
    {"type": "string", "enum": [NO_CONTACT]},
    description="`none`: the monitors nobody is the contact of.",
    examples=[OpenApiExample("no contact", value=NO_CONTACT)],
)
IN_MAINTENANCE = OpenApiParameter(
    "in_maintenance",
    bool,
    description=(
        "`true`: the monitors in a maintenance window now, whose "
        "`maintenance_until` is ahead. `false`: the others."
    ),
)
LIMIT = openapi.limit_parameter("Monitors")
OFFSET = openapi.offset_parameter("by id")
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
    summary="List the monitors",
    description=(
        "Every monitor of the organization, by id, each with its team and latest "
        "check, whatever your role: every member reads them all. With `team`, "
        "those of one team, or those in none; with `in_maintenance`, those in a "
        "maintenance window, or the others; with `contact=none`, those nobody is "
        "the contact of. Filters combine. Two kinds of page: without `after` "
        "(`limit` and `offset`, or "
        "nothing) the answer has `count`, `next`, `previous` and `results`; with "
        "`after`, only `next` and `results`. Follow `next` until it is null."
    ),
    tags=["monitors"],
    parameters=[
        *TENANT_PARAMETERS,
        TEAM,
        IN_MAINTENANCE,
        CONTACT,
        LIMIT,
        OFFSET,
        AFTER,
    ],
    responses={
        200: MONITOR_PAGE,
        400: openapi.field_errors(
            "`team` is neither a team's id nor `none`, or no team of this "
            "organization has that id; `in_maintenance` is neither true nor false; "
            "`contact` is not `none`; or `after` is not a number of 0 or more.",
            bad_team={"team": [NOT_A_TEAM_FILTER]},
            unknown_team={"team": [UNKNOWN_TEAM]},
            bad_in_maintenance={"in_maintenance": ['"yes" is not a valid choice.']},
            bad_contact={"contact": ['"me" is not a valid choice.']},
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
        "Pulse checks it within about 10 seconds, then every `interval_s`. You are "
        "its contact unless `contact_id` names another active member, or `null` "
        "nobody: that is for whoever may set its contact, the lead of its team, an "
        "admin or the owner. Another member's id is for an admin or the owner only: "
        "a lead whose organization role is member sets it by email afterwards. "
        "A key's monitor has no contact; a key names one afterwards, by email "
        "(`PUT /t/<slug>/monitors/<id>/contact/`): no key names anyone by id. "
        "`team_id` is required: the id of one of the organization's "
        "teams (`GET /t/<slug>/teams/`), or `null` for a monitor of the "
        "organization's own, in no team. In a team, its lead and members may "
        "create it, and admins and the owner; in no team, admins and the owner "
        "only; created public, or in maintenance more than 24 hours ahead, a lead "
        "of its team, an admin or the owner. Its URL holds no user name or password, "
        "since every member of the organization can read it, and its host must "
        "not be on a private or internal address; a host that does not resolve yet "
        "is accepted."
    ),
    tags=["monitors"],
    parameters=TENANT_PARAMETERS,
    request=MonitorCreateSerializer,
    responses={
        201: MonitorSerializer,
        400: CREATE_ERRORS,
        403: openapi.coded_error(
            "`role_not_allowed`: your role may not create a monitor there, not a "
            "public one, or not with this contact. The role is checked before "
            "`contact_id`: a member of the team naming anyone else gets this 403 "
            "whether or not they are a member. The body is checked first: an invalid "
            "one is a 400, except `timeout_s` against `interval_s` and "
            "`degraded_latency_ms` against `timeout_s`, compared as the monitor is "
            "saved, after the role. `key_not_allowed`: an API key whose role allows "
            "the rest named a contact by `contact_id`.",
            role_not_allowed=openapi.ROLE_NOT_ALLOWED,
            key_not_allowed=openapi.KEY_NOT_ALLOWED,
        ),
        409: NAME_TAKEN,
        **TENANT_ERRORS,
        **openapi.LOOKUP_ERRORS,
    },
    examples=[
        OpenApiExample("shop, in no team", request_only=True, value=NEW_SHOP),
        OpenApiExample("erp-login, in a team", request_only=True, value=ERP_LOGIN),
        OpenApiExample(
            "shop",
            response_only=True,
            status_codes=[201],
            value={
                **SHOP,
                "last_checked_at": None,
                "latest_check": None,
                "state": "unknown",
            },
        ),
        OpenApiExample(
            "erp-login",
            response_only=True,
            status_codes=[201],
            value={
                **SHOP,
                **{k: v for k, v in ERP_LOGIN.items() if k != "team_id"},
                "id": 41,
                "team": {"id": 3, "name": "ERP"},
                "latency_threshold": {"ms": 800, "source": "team"},
                "availability_target": "99.500",
                "availability_target_from": "2026-12-01",
                "availability_target_in_force": "99.500",
                "is_public": False,
                "time_to_detect_s": 180,
                "time_to_resolve_s": 120,
                "created_at": "2026-12-01T10:15:02Z",
                "last_checked_at": None,
                "next_check_at": "2026-12-01T10:15:02Z",
                "latest_check": None,
                "state": "unknown",
            },
        ),
    ],
)

monitors_retrieve = extend_schema(
    operation_id="monitors_retrieve",
    summary="Get a monitor",
    description=(
        "One monitor of the organization, with its latest check. Every member "
        "reads every monitor."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    responses={200: MonitorSerializer, **MONITOR_ERRORS},
    examples=[OpenApiExample("shop", response_only=True, value=SHOP)],
)

DELETED_SHOP = {
    **SHOP,
    "next_check_at": None,
    "deleted_at": "2026-11-30T08:15:00Z",
    "purge_after": "2026-12-30T08:15:00Z",
}

monitors_deleted_list = extend_schema(
    operation_id="monitors_deleted_list",
    summary="List the deleted monitors",
    description=(
        "The organization's deleted monitors that can still be restored (until "
        "`purge_after`), newest deletion first, each with what the monitor list "
        "shows plus `deleted_at` and `purge_after`; `next_check_at` is null, and so "
        "is `latest_check` once its raw checks are past their retention. Every "
        "member reads them all. Pages with `limit` and `offset`; follow `next` until "
        "it is null."
    ),
    tags=["monitors"],
    parameters=[
        *TENANT_PARAMETERS,
        LIMIT,
        openapi.offset_parameter("newest deletion first"),
    ],
    responses={200: DeletedMonitorPageSerializer, **TENANT_ERRORS},
    examples=[
        OpenApiExample(
            "one deleted",
            response_only=True,
            value={
                "count": 1,
                "next": None,
                "previous": None,
                "results": [DELETED_SHOP],
            },
        )
    ],
)

monitors_restore = extend_schema(
    operation_id="monitors_restore",
    summary="Restore a deleted monitor",
    description=(
        "Live again until its `purge_after`, with its checks, uptime and incidents. "
        "An incident its deletion closed stays closed (`closed_reason: "
        "monitor_deleted`); checks resume at the next tick. It comes back in the team "
        "it was in, or at organization level if that team was deleted. No request "
        "body; one sent is ignored. 404 for a monitor that is live, unknown, or past "
        "`purge_after`; 409 when a live monitor has its name: rename that one "
        "first. A second call answers 404.\n\n"
        f"Who may: whoever may delete it, {LEAD_OR_ABOVE}"
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=None,
    responses={
        200: MonitorSerializer,
        403: openapi.role_refused("Your role may not restore this monitor."),
        409: NAME_TAKEN,
        **MONITOR_ERRORS,
    },
    examples=[OpenApiExample("shop", response_only=True, value=SHOP)],
)

monitors_partial_update = extend_schema(
    operation_id="monitors_partial_update",
    summary="Change a monitor",
    description=(
        "Changes the fields sent, the others stay. `timeout_s` must stay below "
        "`interval_s`, compared with the stored one when only one is sent.\n\n"
        f"Who may: {TEAM_OR_ABOVE} Making it public or private, or renaming it "
        "while it is public, writes on the public status page: the lead of its "
        "team, an admin or the owner.\n\n"
        "Slow answers: `degraded_latency_ms` sets its own slow-response threshold, "
        "below `timeout_s` × 1000; `null` goes back to its team's default. From the "
        "next check on, a correct answer slower than it is `degraded`: `degraded` "
        "checks open a `latency` incident as failed ones open an availability "
        "incident, and fast ones in a row resolve it the same way. Checks "
        "already made are not judged again.\n\n"
        "Availability target: `availability_target`, a percent from 90 to 99.999, "
        "is what the reliability report judges this monitor by; `null` removes it. "
        "Its team's target does not apply to it. A change is dated from the next UTC "
        "day, `availability_target_from`; the last one of a day replaces those before "
        "it, and sending the target in force cancels it.\n\n"
        "Around a deploy: before it, send `maintenance_until`, a time in the "
        "future (`2026-11-25T10:30:00Z`; a time without an offset is UTC). Checks "
        "go on and are recorded as run during maintenance, which uptime leaves "
        "out, and no incident opens until then. An incident open since before the "
        "window still resolves when checks pass, and its checks still count in "
        "uptime: an outage that began before the window is still an outage. One "
        "opened by hand during the window stays open until it ends. After the "
        "window, an incident opens once checks made after it fail, as many as "
        "always. After the deploy, send `null` to end it sooner.\n\n"
        "A member of the monitor's team may set an end at most 24 hours after the "
        "window's start, `maintenance_started_at`, which moving the end keeps: "
        "renewing a window does not go past it. A later end needs the lead of the "
        "team, an admin or the owner. Anyone who may change the monitor may "
        "shorten or end any window. Nobody sets an end more than 92 days from now."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=MonitorSerializer,
    responses={
        200: MonitorSerializer,
        400: FIELD_ERRORS,
        403: openapi.role_refused(
            "Your role may not change this monitor, or not this way. The body is "
            "checked first: an invalid one is a 400, except `timeout_s` against "
            "`interval_s` and `degraded_latency_ms` against `timeout_s`, compared "
            "as the monitor is saved, after the role."
        ),
        409: NAME_TAKEN,
        **MONITOR_ERRORS,
        **openapi.LOOKUP_ERRORS,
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
            "expect 200 or 301",
            request_only=True,
            value={"expected_status": {"classes": [], "codes": [200, 301]}},
        ),
        OpenApiExample(
            "slow above 1.5 s", request_only=True, value={"degraded_latency_ms": 1500}
        ),
        OpenApiExample(
            "a 99.9% target", request_only=True, value={"availability_target": "99.9"}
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
    description=(
        "Hidden from every answer and no longer checked from the commit on; kept "
        "with its checks, incidents and alerts until `purge_after`, "
        "`PULSE_GRACE_DAYS` days later, and restorable until then (`POST "
        "/monitors/{id}/restore/`). Its name is free at once. An incident open "
        "now ends with `closed_reason: monitor_deleted`, and a receiver told it "
        "opened gets `incident.closed`. A second call answers 404. "
        f"Who may: {LEAD_OR_ABOVE}"
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    responses={
        204: OpenApiResponse(description="Deleted. No body."),
        403: openapi.role_refused("Your role may not delete this monitor."),
        **MONITOR_ERRORS,
    },
)

monitors_team_update = extend_schema(
    operation_id="monitors_team_update",
    summary="Move a monitor to a team",
    description=(
        "Into one of the organization's teams, by its id, or to organization level "
        "with `null`. Only its team changes: its checks, uptime, incidents, alerts "
        "and contact stay with it, and an open incident stays open. Its team's "
        "people may then change it, where before its old team's did. The same team "
        "again changes nothing. Who may: an admin or the owner."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=MonitorTeamSerializer,
    responses={
        200: MonitorSerializer,
        400: openapi.field_errors(
            "`team_id` is missing, not a number, or no team of this organization "
            "has it.",
            no_team_id={"team_id": ["This field is required."]},
            not_a_number={"team_id": ["A valid integer is required."]},
            unknown_team={"team_id": [UNKNOWN_TEAM]},
        ),
        403: openapi.role_refused(
            "Only an admin or the owner moves monitors. The body is checked first: "
            "an invalid one is a 400."
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample("into ERP", request_only=True, value={"team_id": 3}),
        OpenApiExample(
            "to organization level", request_only=True, value={"team_id": None}
        ),
        OpenApiExample(
            "shop, in ERP",
            response_only=True,
            status_codes=[200],
            value={**SHOP, "team": {"id": 3, "name": "ERP"}},
        ),
    ],
)

CONTACT_ROLE = (
    "the lead of the monitor's team, an admin or the owner; for a monitor in no "
    "team, an admin or the owner."
)
BY_ID = (
    "A lead whose organization role is member names others by `email`: by "
    "`contact_id` only themselves or `null`, since the answer shows the contact's "
    "email and the member list is the owner's and admins'."
)

monitors_contact_update = extend_schema(
    operation_id="monitors_contact_update",
    summary="Set a monitor's contact",
    description=(
        "The person to ask about the monitor: an active member of the organization, "
        "named by `contact_id` (their membership id) or by `email`, in or out of "
        "its team. `contact_id: null` clears it. Send one of the two. It gives no "
        "access: every member reads every monitor. Only the contact changes: its "
        "team, checks, uptime, incidents and alerts stay, and it is still checked. "
        "The same contact again changes nothing.\n\n"
        f"Who may: {CONTACT_ROLE} {BY_ID} Your role is checked before the person is "
        "looked up. No password is asked again."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=MonitorContactSerializer,
    responses={
        200: MonitorSerializer,
        400: openapi.field_errors(
            "Both or neither of `contact_id` and `email` were sent, one is "
            "malformed, or it names no active member of this organization: another "
            "organization's, one whose account is gone and nobody answer the same.",
            both={"non_field_errors": ["Send contact_id or email, not both."]},
            neither={"non_field_errors": ["Send contact_id or email."]},
            not_a_member={"contact_id": [NOT_A_MEMBER]},
            no_member_with_email={"email": [NO_MEMBER_WITH_EMAIL]},
        ),
        403: openapi.coded_error(
            "`role_not_allowed`: your role may not set this monitor's contact. The "
            "body is checked first: an invalid one is a 400. `key_not_allowed`: an "
            "API key named someone by `contact_id`; a key names a contact by "
            "`email`.",
            role_not_allowed=openapi.ROLE_NOT_ALLOWED,
            key_not_allowed=openapi.KEY_NOT_ALLOWED,
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "by email", request_only=True, value={"email": "dan@acme.example"}
        ),
        OpenApiExample("by id", request_only=True, value={"contact_id": 14}),
        OpenApiExample("nobody", request_only=True, value={"contact_id": None}),
        OpenApiExample(
            "shop, asked of dan",
            response_only=True,
            status_codes=[200],
            value={**SHOP, "contact": {"id": 14, "email": "dan@acme.example"}},
        ),
    ],
)

monitors_contact_destroy = extend_schema(
    operation_id="monitors_contact_destroy",
    summary="Clear a monitor's contact, or step down",
    description=(
        "The monitor has no contact afterwards, and is still checked. Its contact "
        "may always step down, whatever their role, and still reads it. Clearing "
        f"someone else: {CONTACT_ROLE} A monitor with no contact: `204`, nothing "
        "changes. No body."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=None,
    responses={
        204: OpenApiResponse(description="No contact now. No body."),
        403: openapi.role_refused(
            "You are not its contact, and your role may not set it."
        ),
        **MONITOR_ERRORS,
    },
)

# The monitor's part of a "check now" answer while its scheduled checks pass.
UP_ON_SCHEDULE = {
    "recorded": False,
    "state": "up",
    "open_incidents": [],
    "next_check_at": "2026-11-25T09:42:00Z",
}

monitors_check = extend_schema(
    operation_id="monitors_check",
    summary="Check a monitor now",
    description=(
        "A diagnostic: calls the monitor's URL once, judges the answer as a "
        "scheduled check does, and gives you the result. Nothing is recorded: the "
        "monitor's state, uptime, incidents and alerts come from its scheduled "
        "checks only, and `next_check_at` does not move. So a passing result does "
        "not close an open incident, nor a failing one open one: `state`, "
        "`open_incidents` and `next_check_at` say where the monitor stands. "
        "Always 200 once the monitor is found and your role allows it: a target "
        "that is down is a result, with `outcome` `down`, `ok` false and the reason "
        "in `error_type`. Takes up to `timeout_s` seconds. One runs at a time in an "
        "organization, and only a few in all of Pulse: with no place free, 429 with "
        "`limit` `checks_now_at_once`, and nothing is called. No request body. "
        f"Who may: {TEAM_OR_ABOVE}"
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=None,
    responses={
        200: CheckResultSerializer,
        403: openapi.role_refused("Your role may not check this monitor now."),
        **MONITOR_ERRORS,
        429: openapi.tenant_throttled(
            "Or another check now is still running, in this organization or "
            "elsewhere in Pulse: `limit` is `checks_now_at_once`.",
            another_check_now_running={
                "detail": "Request was throttled. Expected available in 5 seconds.",
                "limit": "checks_now_at_once",
            },
        ),
    },
    examples=[
        OpenApiExample(
            "up",
            response_only=True,
            status_codes=[200],
            value={
                "outcome": "up",
                "ok": True,
                "status_code": 200,
                "latency_ms": 84,
                "error_type": None,
                **UP_ON_SCHEDULE,
            },
        ),
        OpenApiExample(
            "slow",
            response_only=True,
            status_codes=[200],
            value={
                "outcome": "degraded",
                "ok": True,
                "status_code": 200,
                "latency_ms": 1240,
                "error_type": None,
                **UP_ON_SCHEDULE,
            },
        ),
        OpenApiExample(
            "down",
            response_only=True,
            status_codes=[200],
            value={
                "outcome": "down",
                "ok": False,
                "status_code": None,
                "latency_ms": 5003,
                "error_type": "timeout",
                **UP_ON_SCHEDULE,
            },
        ),
        OpenApiExample(
            "passes_with_an_incident_open",
            summary="Passes, with an incident still open",
            response_only=True,
            status_codes=[200],
            value={
                "outcome": "up",
                "ok": True,
                "status_code": 200,
                "latency_ms": 91,
                "error_type": None,
                "recorded": False,
                "state": "down",
                "open_incidents": [
                    {
                        "id": 31,
                        "kind": "availability",
                        "cause": "3 failed checks in a row",
                        "opened_at": "2026-11-25T09:38:02Z",
                    }
                ],
                "next_check_at": "2026-11-25T09:42:00Z",
            },
        ),
    ],
)

DAYS = OpenApiParameter(
    "days",
    int,
    enum=UPTIME_WINDOWS_DAYS,
    default=7,
    description="The window: 7, 30 or 90 days, 7 unless given.",
)
OTHER_DAYS = {"days": ['"14" is not a valid choice.']}

monitors_uptime = extend_schema(
    operation_id="monitors_uptime",
    summary="A monitor's uptime",
    description=(
        "The share of time the monitor was up and the 95th percentile of its checks' "
        "latency, over the last 7, 30 or 90 days, from the top of the hour they begin "
        "in. Each check counts for the time until the next one, at most its interval "
        "plus 10 seconds. Time in maintenance is left out of the share, and its own "
        "share is given next to it; time no check stands for is unobserved, neither up "
        "nor down. With nothing observed outside maintenance, the uptime is null. "
        "These are Pulse's own probes, one every `interval_s`, not the traffic of the "
        "service's users."
    ),
    tags=["monitors"],
    parameters=[*MONITOR_PARAMETERS, DAYS],
    responses={
        200: UptimeSerializer,
        400: openapi.field_errors("`days` is not 7, 30 or 90.", other_days=OTHER_DAYS),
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
                "maintenance_percent": 0.42,
                "p95_latency_ms": 212,
                "checks": 43160,
                "coverage_percent": 99.86,
                "unobserved_minutes": 59.84,
                "checks_due": 43220,
                "completion_percent": 99.86,
            },
        ),
    ],
)

NO_CAUSE = dict.fromkeys(Check.ErrorType.values, 0)
NO_CLASS = dict.fromkeys(STATUS_CLASSES, 0)


def breakdown_day(
    day: str, checks: int, degraded: int, failed: int, passing_p95: int
) -> dict[str, Any]:
    """A day of erp-login's week: every check answered 200, but the failed ones 503,
    and none was lost."""
    return {
        "date": day,
        "checks": checks,
        "outcomes": {
            "up": checks - degraded - failed,
            "degraded": degraded,
            "down": failed,
            "invalid": 0,
        },
        "status_classes": {**NO_CLASS, "2xx": checks - failed, "5xx": failed},
        "p95_latency_ms": {"passing": passing_p95},
        "coverage_percent": 100.0,
        "unobserved_minutes": 0.0,
    }


monitors_breakdown = extend_schema(
    operation_id="monitors_breakdown",
    summary="A monitor's checks, broken down",
    description=(
        "The monitor's checks over the last 7, 30 or 90 days, counted by outcome, "
        "by status class and code, and by cause of failure, with two p95 latencies, "
        "and the shares of its time up, in maintenance, slow and observed; with "
        "`per=day`, the counts per UTC day. Every member reads it.\n\n"
        "The window starts at the top of an hour (`from`). Counts are of checks and "
        "exact; shares are of time: each check counts for the time until the next one, "
        "at most its interval plus 10 seconds. Over 30 and 90 days, once the hourly "
        "sums reach into the window, the p95s are within 5%. Hours summed up "
        "before codes and causes were kept (only in development and load-test "
        "databases) have no codes, causes or `passing` latencies: they count in "
        "`checks`, `outcomes`, the percentages and `p95_latency_ms.all` only.\n\n"
        "`invalid` checks judged nothing: Pulse's own network failed at the same "
        "time. They are counted in `outcomes.invalid` and `completion_percent`, not in "
        "`checks`, codes, causes or latencies, and their time is unobserved.\n\n"
        "A code from 600 to 999 is counted under `other`. A code's name is "
        "Python's, never the text the server sent with it.\n\n"
        "Pulse's own requests, one every `interval_s`, from Pulse's host: not the "
        "error rate or latency of the service's users."
    ),
    tags=["monitors"],
    parameters=[
        *MONITOR_PARAMETERS,
        DAYS,
        OpenApiParameter(
            "per",
            str,
            enum=[PER_DAY],
            description="`day`: `per_day` holds the counts of each UTC day; null "
            "without it.",
        ),
    ],
    responses={
        200: BreakdownSerializer,
        400: openapi.field_errors(
            "`days` is not 7, 30 or 90, or `per` is not `day`.",
            other_days=OTHER_DAYS,
            other_per={"per": ['"week" is not a valid choice.']},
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
                "from": "2026-11-01T10:00:00Z",
                "to": "2026-12-01T10:20:31Z",
                "checks": 43212,
                "outcomes": {"up": 41990, "degraded": 820, "down": 402, "invalid": 6},
                "uptime_percent": 99.07,
                "maintenance_percent": 0.0,
                "coverage_percent": 99.98,
                "unobserved_minutes": 8.5,
                "checks_due": 43221,
                "completion_percent": 99.99,
                "slow_percent": 1.92,
                "status_classes": {
                    **NO_CLASS,
                    "2xx": 41010,
                    "3xx": 1800,
                    "4xx": 12,
                    "5xx": 330,
                },
                "status_codes": [
                    {"code": 200, "name": "OK", "checks": 41010},
                    {"code": 301, "name": "Moved Permanently", "checks": 1800},
                    {"code": 404, "name": "Not Found", "checks": 12},
                    {"code": 502, "name": "Bad Gateway", "checks": 20},
                    {"code": 503, "name": "Service Unavailable", "checks": 310},
                ],
                "no_response": 60,
                "errors": {
                    **NO_CAUSE,
                    "wrong_status": 342,
                    "timeout": 50,
                    "dns": 8,
                    "blocked": 2,
                },
                "p95_latency_ms": {"all": 640, "passing": 410},
                "per_day": None,
            },
        ),
        OpenApiExample(
            "per day, over 7 days",
            response_only=True,
            status_codes=[200],
            value={
                "days": 7,
                "from": "2026-11-24T10:00:00Z",
                "to": "2026-12-01T10:20:31Z",
                "checks": 10101,
                "outcomes": {"up": 9922, "degraded": 96, "down": 83, "invalid": 0},
                "uptime_percent": 99.18,
                "maintenance_percent": 0.0,
                "coverage_percent": 100.0,
                "unobserved_minutes": 0.0,
                "checks_due": 10101,
                "completion_percent": 100.0,
                "slow_percent": 0.96,
                "status_classes": {**NO_CLASS, "2xx": 10018, "5xx": 83},
                "status_codes": [
                    {"code": 200, "name": "OK", "checks": 10018},
                    {"code": 503, "name": "Service Unavailable", "checks": 83},
                ],
                "no_response": 0,
                "errors": {**NO_CAUSE, "wrong_status": 83},
                "p95_latency_ms": {"all": 620, "passing": 560},
                "per_day": [
                    breakdown_day("2026-11-24", 840, 0, 0, 300),
                    breakdown_day("2026-11-25", 1440, 2, 0, 310),
                    breakdown_day("2026-11-26", 1440, 4, 3, 340),
                    breakdown_day("2026-11-27", 1440, 9, 7, 420),
                    breakdown_day("2026-11-28", 1440, 15, 12, 510),
                    breakdown_day("2026-11-29", 1440, 22, 20, 580),
                    breakdown_day("2026-11-30", 1440, 30, 29, 700),
                    breakdown_day("2026-12-01", 621, 14, 12, 690),
                ],
            },
        ),
    ],
)

AN_OUTAGE = {
    "id": 17,
    "monitor": 5,
    "kind": "availability",
    "opened_at": "2026-12-14T03:12:00Z",
    "resolved_at": "2026-12-14T03:40:00Z",
    "closed_reason": "recovered",
    "cause": "3 failed checks in a row",
    "opened_by_hand": False,
    "pattern": "outage",
    "recovery_passes": 2,
    "first_failed_at": "2026-12-14T03:10:00Z",
    "error_type": "wrong_status",
    "status_code": 503,
    "fail_threshold": 3,
    "interval_s": 60,
}

monitors_incidents_list = extend_schema(
    operation_id="monitors_incidents_list",
    summary="A monitor's incidents",
    description=(
        "Every incident of the monitor, newest first, open ones included: when it "
        "opened and ended and how, and what it opened on. Its alerts, and how much of "
        "it Pulse did not see, are in each one's detail. Every member and key that "
        "reads the monitor reads them. A deleted monitor's are not listed until it is "
        "restored. Pages: `?before=<last id>&limit=`; follow `next` until it is null."
    ),
    tags=["monitors"],
    parameters=[
        *MONITOR_PARAMETERS,
        OpenApiParameter(
            "open",
            {"type": "string", "enum": ["true"]},
            description="`true`: only those that have not ended, at most one of each "
            "`kind`.",
        ),
        OpenApiParameter(
            "before",
            {"type": "integer", "minimum": 1},
            description="The page after this incident id, from `next`; none for the "
            "newest.",
        ),
        openapi.limit_parameter("Incidents"),
    ],
    responses={
        200: IncidentPageSerializer,
        400: openapi.field_errors(
            "`open` is not `true`, or `before` is not an id.",
            bad_open={"open": ['"yes" is not a valid choice.']},
            bad_before={
                "before": ["Must be the id of the last row seen, from `next`."]
            },
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "An outage that ended",
            response_only=True,
            status_codes=[200],
            value={"next": None, "results": [AN_OUTAGE]},
        )
    ],
)

monitors_incidents_retrieve = extend_schema(
    operation_id="monitors_incidents_retrieve",
    summary="One incident",
    description=(
        "The incident as the list has it, with `unobserved_minutes`, how much of it "
        "Pulse did not see, and what each of its alerts came to: the status of every "
        "delivery, by id. Where they went, and why one was not sent, is in "
        "`/t/<slug>/monitors/<id>/alerts/`."
    ),
    tags=["monitors"],
    parameters=[
        *MONITOR_PARAMETERS,
        OpenApiParameter(
            "incident_id",
            int,
            OpenApiParameter.PATH,
            description="The incident's id.",
            examples=[OpenApiExample("17", value=17)],
        ),
    ],
    responses={
        200: IncidentDetailSerializer,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no such monitor in this organization, or no such incident "
            "of this monitor.",
            no_organization="Not found.",
            no_monitor="Monitor 5 not found.",
            no_incident="Incident 17 not found.",
        ),
    },
    examples=[
        OpenApiExample(
            "Ten minutes of it unseen",
            response_only=True,
            status_codes=[200],
            value={
                **AN_OUTAGE,
                "unobserved_minutes": 10.0,
                "alerts": [
                    {
                        "id": 31,
                        "kind": "opened",
                        "created_at": "2026-12-14T03:12:00Z",
                        "routed": True,
                        "deliveries": [
                            {"id": 41, "status": "sent"},
                            {"id": 42, "status": "failed"},
                        ],
                    },
                    {
                        "id": 32,
                        "kind": "resolved",
                        "created_at": "2026-12-14T03:40:00Z",
                        "routed": True,
                        "deliveries": [{"id": 43, "status": "sent"}],
                    },
                ],
            },
        )
    ],
)

monitors_incidents_create = extend_schema(
    operation_id="monitors_incidents_create",
    summary="Open an incident by hand",
    description=(
        "For an outage Pulse cannot see, such as a planned one; the body may be "
        "empty. `kind` is `availability` unless given; a `latency` one announces "
        "slowness. It is resolved like any other of its kind, at a check once the "
        "last checks pass, or for `latency` the last correct answers are fast "
        "(two in a row unless the server is set otherwise), those made before it "
        "included: on a monitor that passes and is not slow, at its next check. "
        "Its alerts go out the same way. No call resolves it by "
        "hand. During maintenance it is opened all the same, and stays open, the "
        "monitor `down` (or `degraded`) on the status page, until maintenance has "
        "ended and checks pass.\n\n"
        f"Who may: {TEAM_OR_ABOVE} On a public monitor its cause is text on the "
        "status page: the lead of its team, an admin or the owner. The page lists "
        "only incidents opened since the monitor was last made public."
    ),
    tags=["monitors"],
    parameters=MONITOR_PARAMETERS,
    request=IncidentSerializer,
    responses={
        201: IncidentSerializer,
        400: openapi.field_errors(
            "`cause` is longer than 255 characters, or `kind` is neither "
            "`availability` nor `latency`.",
            cause_too_long={
                "cause": ["Ensure this field has no more than 255 characters."]
            },
            unknown_kind={"kind": ['"saturation" is not a valid choice.']},
        ),
        403: openapi.role_refused(
            "Your role may not open an incident on this monitor, or on a public "
            "one. The body is checked first: an invalid one is a 400."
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
            "slow on purpose",
            request_only=True,
            value={"kind": "latency", "cause": "search slow while the index rebuilds"},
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
                "closed_reason": None,
                "cause": "database upgrade",
                "opened_by_hand": True,
                "pattern": None,
                "recovery_passes": 2,
                "first_failed_at": None,
                "error_type": None,
                "status_code": None,
                "fail_threshold": None,
                "interval_s": None,
            },
        ),
    ],
)


status_retrieve = extend_schema(
    operation_id="status_retrieve",
    summary="The public status page",
    description=(
        "Each public monitor's state, uptime, share of checks run during "
        "maintenance and p95 latency over 90 days, and its latest incidents "
        "opened since it was last made public, with their causes: a `latency` "
        "incident's names the threshold crossed.\n\n"
        "`state` is `down` while an availability incident is open, else "
        "`degraded` (answering, but slowly) while a latency incident is, else "
        "`maintenance` during a maintenance window, else `up`. More values may "
        "come: show one you do not know as unknown.\n\n"
        "Needs no token, and anyone may "
        "read it: a token sent along is not read. Not rate limited. Kept for up "
        "to 15 s, unless the server is set otherwise; an incident opened or "
        "resolved shows at once.\n\n"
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
                        "id": 41,
                        "name": "erp-login",
                        "state": "degraded",
                        "stale": False,
                        "not_checked_since": None,
                        "uptime_percent": 99.99,
                        "maintenance_percent": 0.0,
                        "p95_latency_ms": 1180,
                        "coverage_percent": 100.0,
                        "unobserved_minutes": 0.0,
                        "incidents": [
                            {
                                "id": 31,
                                "kind": "latency",
                                "cause": "3 checks in a row slower than 800 ms "
                                "(team default)",
                                "opened_at": "2026-11-25T09:38:00Z",
                                "resolved_at": None,
                                "closed_reason": None,
                            }
                        ],
                    },
                    {
                        "id": 5,
                        "name": "shop",
                        "state": "up",
                        "stale": False,
                        "not_checked_since": None,
                        "uptime_percent": 99.95,
                        "maintenance_percent": 0.42,
                        "p95_latency_ms": 212,
                        "coverage_percent": 99.86,
                        "unobserved_minutes": 180.0,
                        "incidents": [
                            {
                                "id": 12,
                                "kind": "availability",
                                "cause": "database upgrade",
                                "opened_at": "2026-11-20T22:00:00Z",
                                "resolved_at": "2026-11-20T22:14:00Z",
                                "closed_reason": "recovered",
                            }
                        ],
                    },
                ],
            },
        ),
        OpenApiExample(
            "Acme, while Pulse is not checking",
            response_only=True,
            status_codes=[200],
            value={
                "generated_at": "2026-11-25T09:51:07Z",
                "window_days": 90,
                "monitors": [
                    {
                        "id": 41,
                        "name": "erp-login",
                        "state": "degraded",
                        "stale": True,
                        "not_checked_since": "2026-11-25T09:41:00Z",
                        "uptime_percent": 99.99,
                        "maintenance_percent": 0.0,
                        "p95_latency_ms": 1180,
                        "coverage_percent": 100.0,
                        "unobserved_minutes": 0.0,
                        "incidents": [
                            {
                                "id": 31,
                                "kind": "latency",
                                "cause": "3 checks in a row slower than 800 ms "
                                "(team default)",
                                "opened_at": "2026-11-25T09:38:00Z",
                                "resolved_at": None,
                                "closed_reason": None,
                            }
                        ],
                    },
                    {
                        "id": 5,
                        "name": "shop",
                        "state": "unknown",
                        "stale": False,
                        "not_checked_since": "2026-11-25T09:41:00Z",
                        "uptime_percent": 99.95,
                        "maintenance_percent": 0.42,
                        "p95_latency_ms": 212,
                        "coverage_percent": 99.86,
                        "unobserved_minutes": 180.0,
                        "incidents": [],
                    },
                ],
            },
        ),
    ],
)


NO_INCIDENTS = {
    "count": 0,
    "open": 0,
    "recovered": 0,
    "closed_by_deletion": 0,
    "total_seconds": 0,
    "longest_seconds": 0,
    "mean_seconds_to_resolve": None,
}
ONE_OUTAGE = {
    **NO_INCIDENTS,
    "count": 1,
    "recovered": 1,
    "total_seconds": 7200,
    "longest_seconds": 7200,
    "mean_seconds_to_resolve": 7200,
}
ERP_FIGURES = {
    "monitors": 2,
    "availability_ratio": 0.9860724233983287,
    "availability_percent": "98.60",
    "worst_monitor": {
        "id": 5,
        "name": "erp-api",
        "availability_ratio": 0.9721448467966574,
        "availability_percent": "97.21",
    },
    "slow_percent": 0.35,
    "maintenance_percent": 0.13,
    "coverage_percent": 99.86,
    "coverage_required_percent": 90.0,
    "low_coverage": False,
    "incidents": {"availability": ONE_OUTAGE, "latency": NO_INCIDENTS},
}

ERP_TEAM = {
    "id": 3,
    "name": "ERP",
    **ERP_FIGURES,
    "targets": [
        {
            "from": "2026-11-01",
            "to": "2026-11-30",
            "availability_target": "98.500",
            "met": True,
            "reason": None,
            "budget_used_percent": 92.86,
            "budget_percent_left": 7.14,
            "availability_ratio": 0.9860724233983287,
            "availability_percent": "98.60",
            "coverage_percent": 99.86,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "low_coverage_monitors": [],
            "low_coverage_monitor_count": 0,
        }
    ],
}

ERP_API = {
    "id": 5,
    "name": "erp-api",
    "team": 3,
    "deleted_at": None,
    "availability_ratio": 0.9721448467966574,
    "availability_percent": "97.21",
    "judged_checks": 8616,
    "down_checks": 240,
    "invalid_checks": 0,
    "slow_percent": 0.71,
    "maintenance_percent": 0.27,
    "coverage_percent": 100.0,
    "coverage_required_percent": 90.0,
    "low_coverage": False,
    "observed_minutes": 43080.0,
    "down_minutes": 1200.0,
    "unobserved_minutes": 0.0,
    "checks": 8640,
    "checks_due": 8640,
    "completion_percent": 100.0,
    "p95_latency_ms": 212,
    "top_errors": [
        {"error_type": "timeout", "checks": 200},
        {"error_type": "connection", "checks": 40},
    ],
    "incidents": {
        "availability": ONE_OUTAGE,
        "latency": NO_INCIDENTS,
    },
    "targets": [
        {
            "from": "2026-11-01",
            "to": "2026-11-30",
            "availability_target": "99.500",
            "met": False,
            "reason": None,
            "budget_used_percent": 557.11,
            "budget_percent_left": -457.11,
            "budget_minutes": 215.4,
            "down_minutes": 1200.0,
            "unobserved_minutes": 0.0,
            "availability_ratio": 0.9721448467966574,
            "availability_percent": "97.21",
            "coverage_percent": 100.0,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
        }
    ],
}

ERP_BATCH = {
    "id": 6,
    "name": "erp-batch",
    "team": 3,
    "deleted_at": None,
    "availability_ratio": 1.0,
    "availability_percent": "100.00",
    "judged_checks": 8616,
    "down_checks": 0,
    "invalid_checks": 0,
    "slow_percent": 0.0,
    "maintenance_percent": 0.0,
    "coverage_percent": 99.72,
    "coverage_required_percent": 90.0,
    "low_coverage": False,
    "observed_minutes": 43080.16,
    "down_minutes": 0.0,
    "unobserved_minutes": 119.84,
    "checks": 8616,
    "checks_due": 8640,
    "completion_percent": 99.72,
    "p95_latency_ms": 95,
    "top_errors": [],
    "incidents": {
        "availability": NO_INCIDENTS,
        "latency": NO_INCIDENTS,
    },
    "targets": [],
}

RELIABILITY_PARAMETERS = [
    *TENANT_PARAMETERS,
    OpenApiParameter(
        "days",
        int,
        enum=WINDOWS_DAYS,
        description=f"The last 7, 30 or 90 UTC days, today included; "
        f"{DEFAULT_DAYS} when neither this nor `month` is given.",
    ),
    OpenApiParameter(
        "month",
        {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}$"},
        description=f"A UTC month, YYYY-MM: the current one (to now) or one of "
        f"the {MONTHS_BACK} before it, as far back as daily figures are kept "
        "(PULSE_DAILY_ROLLUP_DAYS). Not with `days`.",
        examples=[OpenApiExample("November 2026", value="2026-11")],
    ),
    OpenApiParameter(
        "team",
        {"type": "string", "pattern": TEAM_FILTER},
        description=(
            "A team's id: that team's part only, its monitors' time in it. "
            "`none`: the part in no team."
        ),
        examples=[
            OpenApiExample("a team", value="3"),
            OpenApiExample("in no team", value=NO_TEAM),
        ],
    ),
]

RELIABILITY_ERRORS = {
    400: openapi.field_errors(
        "`days` is not 7, 30 or 90; `month` is not a month that may be asked "
        "for, or comes with `days`; `team` is neither a team's id nor `none`, or "
        "no team of this organization has that id.",
        other_days=OTHER_DAYS,
        bad_month={"month": ["Give a month from 2025-12 to 2026-12, as YYYY-MM."]},
        month_not_kept={
            "month": [
                "Figures are kept 120 days: give a month from 2026-09 to 2026-12."
            ]
        },
        days_and_month={"month": [DAYS_OR_MONTH]},
        bad_team={"team": [NOT_A_TEAM_FILTER]},
        unknown_team={"team": [UNKNOWN_TEAM]},
    ),
    503: openapi.error(
        "More than three days of the period are not stored yet (after the "
        "upgrade, or after the hourly job stopped), or the report took too long to "
        "compute: one team or a past month takes less. Try again after "
        "`Retry-After` seconds.",
        not_stored=DaysNotStoredYet().args[0],
        too_slow=ReportTooSlow().args[0],
    ),
    **TENANT_ERRORS,
    429: openapi.tenant_throttled(
        "Or the report takes longer than half a second, or the organization's reports "
        "took a second of the last five, and Pulse is busy with another long request: "
        "one of the organization's reports, another organization's, a check now or a "
        "slow lookup of a host (`long_reports_at_once`). A client that asks for one "
        "page after the other is refused only for the others' requests.",
        long_report_while_busy={
            "detail": "Request was throttled. Expected available in 5 seconds.",
            "limit": "long_reports_at_once",
        },
    ),
}

PERIOD_TEXT = (
    f"over the last 7, 30 or 90 UTC days (`days`, {DEFAULT_DAYS} unless given; today "
    "counts up to now) or a UTC calendar month (`month`, the current one or one of the "
    f"{MONTHS_BACK} before it). Any member and any API key reads it."
)
TARGETS_TEXT = (
    "`targets` has an item for each stretch of days with one availability target: "
    "whether it was met on those days, and how much of its error budget, the share of "
    "observed time the target allows down, was used. A target applies from the UTC day "
    "after it was set, so changing one changes no past verdict."
)
RELIABILITY_PAGES = "Pages with `limit` and `offset`; follow `next` until it is null."

reliability_report = extend_schema(
    operation_id="reliability_report",
    summary="The reliability report",
    description=(
        "Availability, slowness, maintenance, coverage and incidents of the "
        f"organization, {PERIOD_TEXT} Its teams and its monitors have their own "
        "routes, in pages: `reliability/teams/` and `reliability/monitors/`, with the "
        "same query.\n\n"
        "Availability is a share of time; a team's and the organization's is the mean "
        "of their monitors'. Unobserved time is never counted as up, maintenance is "
        "left out and shown, and a monitor's past stays with the team it was in then. "
        "`notes` says each rule in a sentence, for all three routes."
    ),
    tags=["monitors"],
    parameters=RELIABILITY_PARAMETERS,
    responses={200: ReliabilitySerializer, **RELIABILITY_ERRORS},
    examples=[
        OpenApiExample(
            "ERP in November",
            response_only=True,
            status_codes=[200],
            value={
                "period": {
                    "from": "2026-11-01T00:00:00Z",
                    "to": "2026-12-01T00:00:00Z",
                    "days": None,
                    "month": "2026-11",
                },
                "notes": NOTES,
                "organization": ERP_FIGURES,
                "monitors_without_team": 0,
            },
        )
    ],
)

reliability_teams = extend_schema(
    operation_id="reliability_teams_list",
    summary="The reliability report's teams",
    description=(
        "Each team any monitor was in, or had an incident opened in, by name then id, "
        f"one deleted since last: its figures over all its monitors, {PERIOD_TEXT} "
        f"{RELIABILITY_PAGES}\n\n"
        f"{TARGETS_TEXT} No verdict when too little of any one of its monitors was "
        "observed, or when some of the time is estimated (`reason`). Information, not "
        "a contractual SLA."
    ),
    tags=["monitors"],
    parameters=[
        *RELIABILITY_PARAMETERS,
        openapi.limit_parameter("Teams", ReportPagination),
        openapi.offset_parameter("by name, then id"),
    ],
    responses={200: ReliabilityTeamPageSerializer, **RELIABILITY_ERRORS},
    examples=[
        OpenApiExample(
            "ERP in November",
            response_only=True,
            status_codes=[200],
            value={"count": 1, "next": None, "previous": None, "results": [ERP_TEAM]},
        )
    ],
)

reliability_monitors = extend_schema(
    operation_id="reliability_monitors_list",
    summary="The reliability report's monitors",
    description=(
        "Each monitor with time in the period, by name then id, a purged one (no name) "
        f"last: its figures {PERIOD_TEXT} {RELIABILITY_PAGES}\n\n"
        f"{TARGETS_TEXT} A monitor is judged by its own target only, never its team's; "
        "no verdict when too little was observed, or when some of the time is "
        "estimated (`reason`). With `team`, only its days in that team are counted and "
        "judged. Information, not a contractual SLA."
    ),
    tags=["monitors"],
    parameters=[
        *RELIABILITY_PARAMETERS,
        openapi.limit_parameter("Monitors", ReportPagination),
        openapi.offset_parameter("by name, then id"),
    ],
    responses={200: ReliabilityMonitorPageSerializer, **RELIABILITY_ERRORS},
    examples=[
        OpenApiExample(
            "ERP in November",
            response_only=True,
            status_codes=[200],
            value={
                "count": 2,
                "next": None,
                "previous": None,
                "results": [ERP_API, ERP_BATCH],
            },
        )
    ],
)


monitors_alerts = extend_schema(
    operation_id="monitors_alerts_list",
    summary="A monitor's alerts",
    description=(
        "Each incident event of the monitor, newest first: whether it was routed, "
        "and what became of it at each destination told (sent, by whom, why not, "
        "when it is tried next). Destinations are named, never where they point; "
        "the owner and admins read a whole delivery at "
        "`/t/<slug>/deliveries/<id>/`. Every member and key that reads the monitor "
        "reads its alerts. A deleted monitor's are not listed until it is restored. "
        "Pages: `?before=<last id>&limit=`; follow `next` until it is null."
    ),
    tags=["monitors"],
    parameters=[
        *MONITOR_PARAMETERS,
        OpenApiParameter(
            "before",
            {"type": "integer", "minimum": 1},
            description="The page after this alert id, from `next`; none for the "
            "newest.",
        ),
        openapi.limit_parameter("Alerts"),
    ],
    responses={
        200: AlertPageSerializer,
        400: openapi.field_errors(
            "`before` is not an id.",
            bad_before={
                "before": ["Must be the id of the last row seen, from `next`."]
            },
        ),
        **MONITOR_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Sent to one, waiting at the other",
            response_only=True,
            status_codes=[200],
            value={
                "next": None,
                "results": [
                    {
                        "id": 31,
                        "incident_id": 17,
                        "kind": "opened",
                        "created_at": "2026-12-14T03:12:00Z",
                        "routed": True,
                        "fallback_used": False,
                        "deliveries": [
                            {
                                "id": 41,
                                "destination": {
                                    "name": "On-call",
                                    "layer": "organization",
                                },
                                "status": "sent",
                                "reason": "",
                                "attempts": 1,
                                "last_status_code": 200,
                                "last_error": "",
                                "sent_at": "2026-12-14T03:12:01Z",
                                "confirmed_by": "receiver",
                                "next_attempt_at": None,
                            },
                            {
                                "id": 42,
                                "destination": {
                                    "name": "Ops mailbox",
                                    "layer": "organization",
                                },
                                "status": "pending",
                                "reason": "",
                                "attempts": 1,
                                "last_status_code": 421,
                                "last_error": "recipient_refused",
                                "sent_at": None,
                                "confirmed_by": None,
                                "next_attempt_at": "2026-12-14T03:12:31Z",
                            },
                        ],
                    }
                ],
            },
        )
    ],
)
