"""What /health and /ready answer. They document the dicts the views build; they
shape nothing."""

from typing import Any

from rest_framework import serializers

from .readiness import CHECKS


class HealthSerializer(serializers.Serializer[Any]):
    """The process answers."""

    status = serializers.ChoiceField(choices=["ok"])


# One entry per dependency in core/readiness.py.
class ReadyChecksSerializer(serializers.Serializer[Any]):
    """Each dependency, and whether it answered."""

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {
            name: serializers.ChoiceField(choices=["ok", "failed"]) for name in CHECKS
        }


class ReadySerializer(serializers.Serializer[Any]):
    """Whether the process and what it needs answer."""

    status = serializers.ChoiceField(
        choices=["ok", "unavailable"],
        help_text="`ok` with 200 when every check answered, otherwise `unavailable` with 503.",
    )
    checks = ReadyChecksSerializer()
