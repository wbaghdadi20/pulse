"""What /health, /ready and /ready/pipeline answer. They document the dicts the
views build; they shape nothing."""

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


class HeldBackSerializer(serializers.Serializer[Any]):
    """Due checks that have waited more than 10 s behind their own organization's, at
    the last tick."""

    organizations = serializers.IntegerField(help_text="How many have such checks.")
    checks = serializers.IntegerField(help_text="How many such checks, in all of them.")
    longest_wait_s = serializers.IntegerField()


class PipelineSerializer(serializers.Serializer[Any]):
    """Whether Pulse is doing its work."""

    status = serializers.ChoiceField(
        choices=["ok", "degraded"],
        help_text="`ok` with 200 when every signal holds, otherwise `degraded` with 503.",
    )


class PipelineSignalsAnswerSerializer(PipelineSerializer):
    """The same, which signal failed and what is held back: for the metrics token's
    holder only."""

    signals = PipelineSignalsSerializer()
    held_back = HeldBackSerializer(
        allow_null=True,
        help_text="Never makes the answer `degraded`: an organization's own share of "
        "the worker is in use. `null` when the scheduler has not said so for 15 s.",
    )
