"""What /health, /ready, /ready/pipeline and /ready/backups answer. They document
the dicts the views build; they shape nothing."""

from typing import Any

from rest_framework import serializers

from .backup_status import OF_DUMPS, CopyState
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


class PipelineSerializer(serializers.Serializer[Any]):
    """Whether Pulse is doing its work."""

    status = serializers.ChoiceField(
        choices=["ok", "degraded"],
        help_text="`ok` with 200 when every signal holds, otherwise `degraded` with 503.",
    )


class PipelineSignalsAnswerSerializer(PipelineSerializer):
    """The same, and which signal failed: for the metrics token's holder only."""

    signals = PipelineSignalsSerializer()


class BackupsSerializer(serializers.Serializer[Any]):
    """Whether what was lost could be restored."""

    status = serializers.ChoiceField(
        choices=["ok", "degraded"],
        help_text="`ok` with 200 when a dump and its off-site copy were made in time, "
        "otherwise `degraded` with 503.",
    )


class BackupCopiesSerializer(serializers.Serializer[Any]):
    """Each kind of copy. Only with the metrics token."""

    dumps = serializers.ChoiceField(
        choices=[state.value for state in OF_DUMPS],
        help_text="The dumps, on Pulse's host. `failing`: the latest failed. `late`: "
        "none good for longer than the interval plus 2 hours, failing or not. "
        "`future`: the last good one is dated after now, so a clock was wrong. "
        "`missing`: none yet. `unknown`: the backup service left no status.",
    )
    offsite = serializers.ChoiceField(
        choices=[state.value for state in CopyState],
        help_text="Their copies elsewhere, likewise. `refused`: one is set up, and its "
        "settings cannot work. `off`: none is set up. `fetch_only`: the server only "
        "reads copies. The last two fail unless it is set not to require a copy.",
    )


class BackupsCopiesAnswerSerializer(BackupsSerializer):
    """The same, and each copy's state: for the metrics token's holder only."""

    copies = BackupCopiesSerializer()
