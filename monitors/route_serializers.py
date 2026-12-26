"""The organization's alert routes, as the API shows and takes them."""

from typing import Any

from rest_framework import serializers
from rest_framework.fields import empty

from core.serializers import CountedListField
from notifications.models import Destination

from .models import AlertRoute, IncidentKind, RouteDisabled, RouteLayer
from .serializers import SeverityField

# The most that matching was measured with (docs/adr/0070, "Limits").
MAX_TAGS_OF_A_ROUTE = 100


class ChoiceOrNullField(serializers.ChoiceField):
    """null in the API for the "" its column holds."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_null=True, **kwargs)

    def run_validation(self, data: Any = empty) -> Any:
        return super().run_validation(data) or ""

    def to_representation(self, value: Any) -> Any:
        return super().to_representation(value) or None


class RouteDestinationSerializer(serializers.ModelSerializer[Destination]):
    """Where a route sends."""

    usable = serializers.BooleanField(
        read_only=True,
        help_text="Whether it can be sent to: active and not deleted. false: this "
        "route sends nothing until it is, or until it names another one.",
    )

    class Meta:
        model = Destination
        fields = ["id", "name", "usable"]
        read_only_fields: list[Any] = fields


class RouteSerializer(serializers.ModelSerializer[AlertRoute]):
    """Sends the alerts that match all its filters to one destination."""

    layer = serializers.ChoiceField(
        choices=RouteLayer.choices,
        read_only=True,
        help_text="Whose it is: `organization` for every route here.",
    )
    destination = RouteDestinationSerializer(read_only=True)
    tag_ids = serializers.ListField(
        child=serializers.IntegerField(),
        read_only=True,
        help_text="Only monitors that have any of these tags when the incident "
        "opens; empty for any monitor.",
    )
    incident_kind = ChoiceOrNullField(
        choices=IncidentKind.choices,
        read_only=True,
        help_text="Only incidents of this kind; null for any.",
    )
    min_severity = SeverityField(
        read_only=True,
        help_text="Only incidents at least this severe; `info` for any.",
    )
    disabled_reason = ChoiceOrNullField(
        choices=RouteDisabled.choices,
        read_only=True,
        help_text="Why Pulse switched it off: `target_purged`, the monitor it named "
        "was removed for good. null when Pulse did not. Values may be added.",
    )
    is_default = serializers.BooleanField(
        read_only=True,
        help_text="Whether it sends every alert: enabled, no filter, and its "
        "destination active and not deleted.",
    )

    class Meta:
        model = AlertRoute
        fields = [
            "id",
            "layer",
            "destination",
            "monitor_id",
            "team_id",
            "contact_id",
            "tag_ids",
            "incident_kind",
            "min_severity",
            "enabled",
            "disabled_reason",
            "is_default",
            "created_at",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "monitor_id": {
                "allow_null": True,
                "help_text": "Only this monitor's incidents; null for any.",
            },
            "team_id": {
                "allow_null": True,
                "help_text": "Only monitors that are in this team when the incident "
                "opens; null for any, those in no team included.",
            },
            "contact_id": {
                "allow_null": True,
                "help_text": "Only monitors whose contact, when the incident opens, "
                "is this membership; null for any.",
            },
            "enabled": {"help_text": "false: it sends nothing."},
        }


class RouteWriteSerializer(serializers.Serializer[Any]):
    """A route: its destination and any filters. An incident must match them all;
    one left out matches any."""

    destination_id = serializers.IntegerField(
        help_text="One of the organization's destinations, from `GET "
        "/t/<slug>/destinations/`; an inactive one is accepted, and gets nothing "
        "until it is active."
    )
    monitor_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Only this monitor's incidents; null for any. To enable a route "
        "with `disabled_reason` `target_purged`, send it in the same request.",
    )
    team_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Only monitors that are in this team when the incident opens (`GET "
        "/t/<slug>/teams/`), those added to it later too; null for any, those in no "
        "team included.",
    )
    contact_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Only monitors whose contact, when the incident opens, is this "
        "active membership (`GET /t/<slug>/members/`); null for any.",
    )
    tag_ids = CountedListField(
        child=serializers.IntegerField(),
        required=False,
        max_length=MAX_TAGS_OF_A_ROUTE,
        help_text="Only monitors that have any of these tags (`GET "
        "/t/<slug>/tags/`) when the incident opens. The list replaces the route's; "
        "empty for any monitor.",
    )
    incident_kind = ChoiceOrNullField(
        choices=IncidentKind.choices,
        required=False,
        help_text="Only incidents of this kind; null for any.",
    )
    min_severity = SeverityField(
        required=False,
        help_text="Only incidents at least this severe: `warning` takes `warning` "
        "and `critical`; `info` takes any.",
    )
    enabled = serializers.BooleanField(
        required=False, help_text="false: it sends nothing. true on a new route."
    )


# The keyset page of core.pagination.AfterIdPagination.
class RoutePageSerializer(serializers.Serializer[Any]):
    """A page of routes, by id."""

    next = serializers.URLField(allow_null=True)
    results = RouteSerializer(many=True)
