from typing import Any

from rest_framework import serializers

from core.serializers import AwareDateTimeField

from .actions import Action
from .models import ACTOR_ROLES, AuditEvent

# Where the column's name is not the monitor's own in the API.
SHOWN_AS = {
    "expected_status_classes": "expected_status.classes",
    "expected_status_codes": "expected_status.codes",
}


class AuditFilterSerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /audit/, given as a plain dict."""

    person = serializers.EmailField(
        required=False,
        help_text="Someone's email: what they did, and what was done to them. Works "
        "after they left, by the email they had then.",
    )
    monitor = serializers.IntegerField(
        min_value=1,
        max_value=2**63 - 1,
        required=False,
        help_text="A monitor's `id`, deleted or not: the entries about it.",
    )
    action = serializers.ChoiceField(
        choices=[(action.value, action.value) for action in Action],
        required=False,
        help_text="What was done, as `monitor.updated`.",
    )

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        # `from` is a Python keyword, so these two cannot be class attributes.
        fields = super().get_fields()
        fields["from"] = AwareDateTimeField(
            source="since",
            required=False,
            help_text="Done at or after this time, with its offset.",
        )
        fields["to"] = AwareDateTimeField(
            source="until",
            required=False,
            help_text="Done before this time, with its offset.",
        )
        return fields

    def validate_person(self, value: str) -> str:
        return value.lower()  # as accounts and entries store it

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "since" in attrs and "until" in attrs and attrs["since"] >= attrs["until"]:
            raise serializers.ValidationError({"to": ["Must be later than `from`."]})
        return attrs


class AuditActorSerializer(serializers.Serializer[AuditEvent]):
    """Who acted, as they were then."""

    email = serializers.CharField(
        source="actor_email",
        help_text="The person's email, `key:<prefix>` for an API key, or `system` for "
        "Pulse itself.",
    )
    role = serializers.ChoiceField(
        source="actor_role",
        choices=[(role, role) for role in ACTOR_ROLES],
        help_text="Their role in the organization, or `system`.",
    )


class AuditEventSerializer(serializers.ModelSerializer[AuditEvent]):
    actor = AuditActorSerializer(source="*")
    changes = serializers.SerializerMethodField(
        help_text="The fields that changed, each with `before` (absent on a creation) "
        "and `after` (absent on a deletion). `shortened` is true on one too long to "
        "keep whole: its values are then the first 200 characters, or absent."
    )

    class Meta:
        model = AuditEvent
        fields = [
            "id",
            "at",
            "actor",
            "action",
            "target_type",
            "target_id",
            "subject_email",
            "changes",
            "request_id",
        ]
        extra_kwargs = {
            "at": {"help_text": "When, on the database's clock."},
            "action": {"help_text": "What was done, as `monitor.updated`."},
            "target_type": {"help_text": "What it was done to, as `monitor`."},
            "target_id": {
                "help_text": "Its id as the API shows it (a membership's for a "
                "member); null for the organization."
            },
            "subject_email": {
                "help_text": "The person the change is about, if any, by the email "
                "they had then; else empty."
            },
            "request_id": {
                "help_text": "The `X-Request-ID` of the request that did it; the caller "
                "may have chosen it."
            },
        }

    def get_changes(self, entry: AuditEvent) -> dict[str, dict[str, Any]]:
        return {
            SHOWN_AS.get(name, name): change for name, change in entry.changes.items()
        }


class AuditPageSerializer(serializers.Serializer[Any]):
    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = AuditEventSerializer(many=True)
