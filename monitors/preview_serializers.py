from typing import Any

from rest_framework import serializers

from notifications.models import DestinationType
from notifications.serializers import DestinationHealthSerializer

from .models import IncidentKind, RouteLayer, Severity
from .preview import Coverage, KindPreview, Told


class ToldDestinationSerializer(serializers.Serializer[Told]):
    """A destination that would be told, never where it points: every member reads
    this."""

    id = serializers.IntegerField(source="destination.pk")
    name = serializers.CharField(source="destination.name")
    type = serializers.ChoiceField(
        source="destination.type", choices=DestinationType.choices
    )
    layer = serializers.ChoiceField(
        choices=RouteLayer.choices,
        help_text="Whose it is: the `organization`'s, somebody's own (`personal`), or "
        "the `monitor`'s own.",
    )
    route_id = serializers.IntegerField(
        help_text="The route that sends there; the oldest, when several do."
    )
    fallback = serializers.BooleanField(
        help_text="Whether that route is a fallback one: told in place of the others."
    )
    health = DestinationHealthSerializer(
        source="destination",
        help_text="What the last delivery attempt or test to it came to. `failing` is "
        "still tried.",
    )


class KindPreviewSerializer(serializers.Serializer[KindPreview]):
    """What an incident of one kind would do."""

    incident_kind = serializers.ChoiceField(choices=IncidentKind.choices)
    coverage = serializers.ChoiceField(
        choices=[(each.value, each.value) for each in Coverage],
        help_text="Who would be told, somebody's own destination left out: `primary` "
        "(a route that is not a fallback one sends it), `fallback` (none of those can, "
        "and fallback routes do) or `none`.",
    )
    reason = serializers.CharField(
        allow_null=True,
        help_text="Why no `primary` would be: `no_matching_route`, "
        "`destination_not_usable` (routes match, and each one's destination is "
        "switched off or deleted), or `no_own_route` (the monitor overrides the "
        "organization's routes and has no enabled one itself). null with `primary`. "
        "It says nothing of somebody's own destination. Values may be added.",
    )
    destinations = ToldDestinationSerializer(
        many=True, help_text="Those told when it opens, by id."
    )
    standby = ToldDestinationSerializer(
        many=True,
        help_text="Those of the matching fallback routes, active and not told when it "
        "opens: the ones to tell if every `primary` fails, by id.",
    )
    personal_not_shown = serializers.IntegerField(
        help_text="How many more would be told: other people's own destinations, which "
        "only the owner and admins see. An API key sees none, whatever its role."
    )


class RoutingPreviewSerializer(serializers.Serializer[Any]):
    """Who would be told if an incident of the monitor opened now."""

    severity = serializers.ChoiceField(
        choices=[(name, name) for name in Severity.labels],
        help_text="The monitor's severity, which the incident would keep: a route may "
        "ask for a lowest one.",
    )
    open_incidents = serializers.IntegerField(
        help_text="How many of its incidents are open. What this answers is not about "
        "them: each keeps the destinations chosen when it opened."
    )
    kinds = KindPreviewSerializer(many=True, help_text="One per kind of incident.")
