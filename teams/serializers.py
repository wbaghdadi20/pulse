from typing import Any

from rest_framework import serializers

from .models import Team


class TeamSummarySerializer(serializers.ModelSerializer[Team]):
    """A team, by its id and name."""

    class Meta:
        model = Team
        fields = ["id", "name"]
        read_only_fields: list[Any] = fields
