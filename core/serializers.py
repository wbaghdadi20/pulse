"""What serializers of several apps share, and what /health, /ready and /ready/pipeline
answer: those document the dicts the views build; they shape nothing."""

from typing import Any

from rest_framework import serializers

from .pipeline import SIGNALS
from .readiness import CHECKS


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


class CountedListField(serializers.ListField):
    """A list with a `max_length`, counted first. DRF counts the items after it has
    checked each, with a message for each wrong one."""

    def to_internal_value(self, data: Any) -> list[Any]:
        limit = self.max_length
        if limit is not None and isinstance(data, list) and len(data) > limit:
            self.fail("max_length", max_length=limit)
        return super().to_internal_value(data)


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
