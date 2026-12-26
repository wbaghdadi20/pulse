"""What /health, /ready and /ready/pipeline answer, documenting the dicts the views
build, and what the serializers of several apps share."""

from datetime import datetime
from typing import Any

from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from .pipeline import SIGNALS
from .readiness import CHECKS

NOT_A_TIME = "A time as 2026-12-14T10:00:00Z, with its offset."


class WholeOnPatch:
    """A PATCH body validated whole, as DRF does unless a view passes
    partial=True. drf-spectacular documents every PATCH body as partial, its
    required fields optional, by setting `partial` on a copy: here it stays False."""

    @property
    def partial(self) -> bool:
        return False

    @partial.setter
    def partial(self, value: bool) -> None:
        pass


class AwareDateTimeField(serializers.DateTimeField):
    """A time with its offset: without one, whose clock it is would be a guess."""

    default_error_messages = {"invalid": NOT_A_TIME}

    def to_internal_value(self, value: Any) -> datetime:
        try:
            parsed = parse_datetime(value) if isinstance(value, str) else None
        except ValueError:  # well formed, but no such day or hour
            parsed = None
        if parsed is None or parsed.tzinfo is None:
            self.fail("invalid")
        return parsed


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


class PipelineSignalsSerializer(serializers.Serializer[Any]):
    """Each signal, and whether it holds. Only with the metrics token."""

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {
            name: serializers.ChoiceField(choices=["ok", "failed"]) for name in SIGNALS
        }


class PipelineSerializer(serializers.Serializer[Any]):
    """Whether Pulse is doing its work."""

    status = serializers.ChoiceField(
        choices=["ok", "degraded"],
        help_text="`ok` with 200 when every signal holds, otherwise `degraded` with 503.",
    )


class PipelineSignalsAnswerSerializer(PipelineSerializer):
    """The same, and which signal failed: for the metrics token's holder only."""

    signals = PipelineSignalsSerializer()
