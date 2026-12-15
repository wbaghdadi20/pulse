from typing import Any

from rest_framework import serializers

from .models import NAME_MAX_LENGTH, Destination, DestinationStatus, DestinationType
from .strategies import MAX_ADDRESS_LENGTH, MAX_URL_LENGTH, STRATEGIES

TYPE_HELP = (
    "`webhook`: Pulse POSTs JSON to `url`, signed with the secret shown once when "
    "it is made. `slack`: a Slack incoming webhook URL. `email`: one address, `to`."
)


def _field_does_not_apply(type_: str, field: str) -> serializers.ValidationError:
    return serializers.ValidationError(
        {field: f"This field does not apply to a {type_} destination."}
    )


class DestinationCreateSerializer(serializers.Serializer[Any]):
    name = serializers.CharField(
        max_length=NAME_MAX_LENGTH,
        help_text="Unique among the organization's destinations.",
    )
    type = serializers.ChoiceField(choices=DestinationType.choices, help_text=TYPE_HELP)
    url = serializers.CharField(
        max_length=MAX_URL_LENGTH,
        required=False,
        write_only=True,
        help_text="For `webhook` and `slack`: http or https, on a public address. "
        "Kept sealed; answers show only its scheme and host.",
    )
    to = serializers.CharField(
        max_length=MAX_ADDRESS_LENGTH,
        required=False,
        help_text="For `email`: the address alone, without a display name.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        fields = STRATEGIES[attrs["type"]].fields
        for field in ("url", "to"):
            if field in attrs and field not in fields:
                raise _field_does_not_apply(attrs["type"], field)
        for field in fields:
            if field not in attrs:
                raise serializers.ValidationError({field: "This field is required."})
        return attrs


class DestinationChangeSerializer(serializers.Serializer[Any]):
    """Any of these; the destination's `type` is in the context."""

    name = serializers.CharField(max_length=NAME_MAX_LENGTH, required=False)
    status = serializers.ChoiceField(
        choices=DestinationStatus.choices,
        required=False,
        help_text="`inactive` stops everything going to it, as after a leaked URL, "
        "until it is `active` again.",
    )
    url = serializers.CharField(
        max_length=MAX_URL_LENGTH,
        required=False,
        write_only=True,
        help_text="A new URL, judged as on create; needs a recent password. A "
        "webhook keeps its secret.",
    )
    to = serializers.CharField(
        max_length=MAX_ADDRESS_LENGTH,
        required=False,
        help_text="A new address; needs a recent password.",
    )
    type = serializers.CharField(
        required=False,
        write_only=True,
        help_text="Cannot change: create another destination.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        type_: str = self.context["type"]
        fields = STRATEGIES[type_].fields
        for field in ("url", "to"):
            if field in attrs and field not in fields:
                raise _field_does_not_apply(type_, field)
        return attrs


_HELP = {
    "id": "`/t/<slug>/destinations/<id>/`.",
    "layer": "`organization`: it receives the organization's alerts.",
    "url": "Webhook and Slack: the scheme and host, and for Slack its first two "
    "parts, then `…`. The rest is never shown again. null for email.",
    "to": "Email: the address. null for the other types.",
    "url_fingerprint": "8 hex characters that tell two URLs apart without showing "
    "them. null for email.",
    "status_reason": "Why Pulse made it inactive, when it did; blank otherwise.",
    "secret_created_at": "When its signing secret was made; null unless a webhook.",
}


class DestinationSerializer(serializers.ModelSerializer[Destination]):
    """A destination, never its sealed URL or secret."""

    layer = serializers.CharField(
        source="scope", read_only=True, help_text=_HELP["layer"]
    )
    url = serializers.CharField(
        source="config.url", read_only=True, allow_null=True, help_text=_HELP["url"]
    )
    to = serializers.CharField(
        source="config.to", read_only=True, allow_null=True, help_text=_HELP["to"]
    )
    url_fingerprint = serializers.CharField(
        source="config.url_fingerprint",
        read_only=True,
        allow_null=True,
        help_text=_HELP["url_fingerprint"],
    )

    class Meta:
        model = Destination
        fields = [
            "id",
            "layer",
            "name",
            "type",
            "url",
            "to",
            "url_fingerprint",
            "status",
            "status_reason",
            "secret_created_at",
            "created_at",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "id": {"help_text": _HELP["id"]},
            "status_reason": {"help_text": _HELP["status_reason"]},
            "secret_created_at": {"help_text": _HELP["secret_created_at"]},
        }


class NewDestinationSerializer(DestinationSerializer):
    """The destination just made and, for a webhook, its signing secret: shown in
    this answer only."""

    secret = serializers.SerializerMethodField(
        help_text="Webhook only, null otherwise: the key of the "
        "`X-Pulse-Signature` HMAC. Pulse keeps it sealed and never shows it again: "
        "store it now."
    )

    class Meta(DestinationSerializer.Meta):
        fields = [*DestinationSerializer.Meta.fields, "secret"]
        read_only_fields: list[Any] = fields

    def get_secret(self, destination: Destination) -> str | None:
        secret: str | None = self.context["secret"]
        return secret


class DeletedDestinationSerializer(DestinationSerializer):
    class Meta(DestinationSerializer.Meta):
        fields = [*DestinationSerializer.Meta.fields, "deleted_at", "purge_after"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            **DestinationSerializer.Meta.extra_kwargs,
            "purge_after": {"help_text": "Restorable until then: `POST .../restore/`."},
        }


# core.pagination.AfterIdPagination.
class DestinationPageSerializer(serializers.Serializer[Any]):
    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = DestinationSerializer(many=True)


class DeletedDestinationPageSerializer(serializers.Serializer[Any]):
    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = DeletedDestinationSerializer(many=True)


class ConfirmSerializer(serializers.Serializer[Any]):
    """The query of a change that would cut a destination off its open incidents."""

    confirm = serializers.BooleanField(
        default=False,
        help_text="`true` to go ahead while the destination has open incidents; "
        "without it, 409 `open_incidents`.",
    )


class OpenIncidentsSerializer(serializers.Serializer[Any]):
    """The 409 of a destination with open incidents."""

    detail = serializers.CharField()
    code = serializers.CharField(help_text="`open_incidents`.")
    count = serializers.IntegerField(
        help_text="The incidents this destination was told of and not yet told the "
        "end of.",
    )
