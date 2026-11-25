from datetime import datetime
from typing import Any

import httpx
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from orgs.models import Membership
from orgs.tenancy import current_schema

from . import ssrf
from .models import Check, Incident, Monitor


class AssigneeSerializer(serializers.ModelSerializer[Membership]):
    """Who the monitor is assigned to. null: nobody."""

    email = serializers.EmailField(
        source="user.email",
        read_only=True,
        allow_null=True,
        help_text="null once their account is gone.",
    )

    class Meta:
        model = Membership
        fields = ["id", "email"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {"id": {"help_text": "Their membership in this organization."}}

    def to_representation(self, instance: Membership) -> dict[str, Any]:
        data = super().to_representation(instance)
        # Never another organization's person, even if a foreign id got stored.
        if instance.organization.schema_name != current_schema():
            data["email"] = None
        return data


# The JSON object services._monitors() builds in SQL.
class LatestCheckSerializer(serializers.Serializer[dict[str, Any]]):
    """The monitor's newest check. null before its first one."""

    checked_at = serializers.DateTimeField()
    ok = serializers.BooleanField()
    status_code = serializers.IntegerField(allow_null=True)
    latency_ms = serializers.IntegerField()
    error_type = serializers.ChoiceField(
        choices=Check.ErrorType.choices, allow_null=True
    )

    def to_representation(self, instance: dict[str, Any]) -> dict[str, Any]:
        # JSON has no timestamp type, so Postgres sends checked_at as text. Parsed
        # here, it is rendered like every other timestamp in the API.
        checked_at = parse_datetime(instance["checked_at"])
        return super().to_representation({**instance, "checked_at": checked_at})


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": {"type": "string"},
        "minProperties": 1,
        "maxProperties": 20,
        "example": {"status": "ok"},
    }
)
class AssertionsField(serializers.JSONField):
    """Any JSON here; validate_assertions refuses all but a flat object of strings."""


# Fields, limits and the URL validator all come from the Monitor model.
class MonitorSerializer(serializers.ModelSerializer[Monitor]):
    """A URL Pulse checks every `interval_s` seconds, assigned to one member or to
    nobody."""

    # Read only: a body cannot assign a monitor. Loaded with the monitor
    # (services._monitors), or the caller's own membership on a new one.
    assignee = AssigneeSerializer(read_only=True, allow_null=True)
    # Absent on a monitor that was not loaded through services._monitors(), which
    # is only one just created: it has no checks, and allow_null renders null.
    latest_check = LatestCheckSerializer(read_only=True, allow_null=True)
    # What ModelSerializer would make of the model's JSONField, documented as the
    # object validate_assertions accepts.
    assertions = AssertionsField(
        required=False,
        allow_null=True,
        help_text=(
            "JSON keys and the string each must equal. When set, a check asks for "
            "JSON, ignores the status code and passes only if every key has its "
            "value. null: judge by `expected_status`."
        ),
    )

    class Meta:
        model = Monitor
        fields = [
            "id",
            "name",
            "url",
            "method",
            "expected_status",
            "timeout_s",
            "interval_s",
            "assertions",
            "is_public",
            "created_at",
            "last_checked_at",
            "next_check_at",
            "maintenance_until",
            "assignee",
            "latest_check",
        ]
        read_only_fields = ["id", "created_at", "last_checked_at", "next_check_at"]
        # ModelSerializer adds a UniqueValidator to `name` (from the model's
        # UniqueConstraint): a SELECT before the INSERT that answers 400 and still
        # races. Uniqueness is left to the database instead; the service turns a
        # violation into 409. max_length is kept: DRF adds it separately.
        extra_kwargs: dict[str, dict[str, Any]] = {
            "name": {"validators": [], "help_text": "Unique in the organization."},
            # The rest: what the API's docs say of each field.
            "url": {
                "help_text": "http or https. Its host must not be on a private or "
                "internal address."
            },
            "expected_status": {
                "help_text": "The status a passing check answers. Ignored when "
                "`assertions` is set."
            },
            "timeout_s": {
                "help_text": "Seconds a check may take in all. Less than `interval_s`."
            },
            "interval_s": {"help_text": "Seconds between checks, up to a day."},
            "is_public": {
                "help_text": "Shown on the organization's public status page."
            },
            "last_checked_at": {"help_text": "null before the first check."},
            "next_check_at": {"help_text": "When the next check is due."},
            "maintenance_until": {
                "help_text": "While in the future, checks run but no incident opens "
                "or resolves and no alert is sent. A time without an offset is UTC. "
                "null: no maintenance."
            },
        }

    def validate_url(self, value: str) -> str:
        """Refuse a URL whose host is on an address checks may not call.

        A host that does not resolve is accepted: there is nothing to reach, and
        each check resolves it again before connecting.
        """
        try:
            ssrf.safe_address(value)
        except ssrf.BlockedAddress:
            raise serializers.ValidationError(
                "This host is on a private or internal address, which Pulse does not check."
            ) from None
        except httpx.InvalidURL:
            raise serializers.ValidationError("Enter a valid URL.") from None
        except OSError:
            pass
        return value

    def validate_maintenance_until(self, value: datetime | None) -> datetime | None:
        if value is not None and value <= timezone.now():
            raise serializers.ValidationError(
                "Must be in the future. Send null to end maintenance now."
            )
        return value

    def validate_assertions(self, value: object) -> dict[str, str] | None:
        """A JSONField accepts any JSON; we want a flat {key: expected string} object."""
        if value is None:
            return None
        if not isinstance(value, dict) or not value:
            raise serializers.ValidationError(
                'Must be a non-empty object: {"key": "expected value"}.'
            )
        if len(value) > 20:
            raise serializers.ValidationError("At most 20 keys.")
        for key, expected in value.items():
            if not isinstance(expected, str):
                raise serializers.ValidationError(
                    f'The expected value for "{key}" must be a string.'
                )
        return value


class IncidentSerializer(serializers.ModelSerializer[Incident]):
    """An incident: a time the monitor was down."""

    class Meta:
        model = Incident
        fields = ["id", "monitor", "kind", "opened_at", "resolved_at", "cause"]
        read_only_fields = ["id", "monitor", "opened_at", "resolved_at"]
        # The "one open incident per kind" rule is enforced by the database, not by DRF.
        validators: list[Any] = []
        extra_kwargs = {
            "cause": {"help_text": "Why, in a few words. Empty unless given."},
            "resolved_at": {"help_text": "null while it is open."},
        }


UPTIME_WINDOWS_DAYS = [7, 30, 90]


class UptimeQuerySerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /monitors/<id>/uptime/."""

    days = serializers.ChoiceField(choices=UPTIME_WINDOWS_DAYS, default=7)


# What the views answer as dicts, described for the OpenAPI schema. They shape
# nothing; tests/core/test_openapi.py compares them with real answers.


# monitors.checks.CheckResult.
class CheckResultSerializer(serializers.Serializer[Any]):
    """One check of the monitor's URL."""

    ok = serializers.BooleanField(help_text="Whether the check passed.")
    status_code = serializers.IntegerField(
        allow_null=True, help_text="null when no answer came."
    )
    latency_ms = serializers.IntegerField()
    error_type = serializers.ChoiceField(
        choices=Check.ErrorType.choices,
        allow_null=True,
        help_text=(
            "Why it failed, null when it passed. `wrong_status`: not "
            "`expected_status`; `assertion_failed`: a key of `assertions` missing or "
            "different; `blocked`: the host is on a private or internal address; "
            "`error`: anything else, such as TLS."
        ),
    )


# services.get_uptime().
class UptimeSerializer(serializers.Serializer[Any]):
    """The monitor's checks over the last `days` days."""

    days = serializers.ChoiceField(choices=UPTIME_WINDOWS_DAYS)
    uptime_percent = serializers.FloatField(
        allow_null=True, help_text="Two decimals. null when there was no check."
    )
    p95_latency_ms = serializers.IntegerField(
        allow_null=True, help_text="null when there was no check."
    )
    checks = serializers.IntegerField()


class StatusIncidentSerializer(serializers.Serializer[Any]):
    """One of the monitor's latest incidents."""

    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Incident.Kind.choices)
    cause = serializers.CharField()
    opened_at = serializers.DateTimeField()
    resolved_at = serializers.DateTimeField(
        allow_null=True, help_text="null while it is open."
    )


class StatusMonitorSerializer(serializers.Serializer[Any]):
    """A public monitor, as the status page shows it."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    state = serializers.ChoiceField(
        choices=["up", "down"], help_text="`down` while an incident is open."
    )
    uptime_percent = serializers.FloatField(
        allow_null=True, help_text="Over `window_days`. null when there was no check."
    )
    p95_latency_ms = serializers.IntegerField(allow_null=True)
    incidents = StatusIncidentSerializer(
        many=True, help_text="The latest three, newest first."
    )


# status_page.build_status_page().
class StatusPageSerializer(serializers.Serializer[Any]):
    """The organization's public status page."""

    generated_at = serializers.DateTimeField()
    window_days = serializers.IntegerField()
    monitors = StatusMonitorSerializer(
        many=True, help_text="The organization's public monitors, by name."
    )


# DRF's LimitOffsetPagination.
class MonitorPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `limit` and `offset`."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = MonitorSerializer(many=True)


# core.pagination.AfterIdPagination.
class MonitorAfterPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `after`."""

    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = MonitorSerializer(many=True)
