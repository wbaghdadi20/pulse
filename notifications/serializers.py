from datetime import datetime
from typing import Any, cast

from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from . import log, ping, services
from .models import (
    ENDED,
    NAME_MAX_LENGTH,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    DestinationType,
    Health,
    Observed,
)
from .strategies import MAX_ADDRESS_LENGTH, MAX_URL_LENGTH, STRATEGIES, ConfirmedBy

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
    "status_reason": "Why Pulse made it inactive, when it did; blank otherwise.",
    "secret_created_at": "When its signing secret was made; null unless a webhook.",
}


class RotateSerializer(serializers.Serializer[Any]):
    mode = serializers.ChoiceField(
        choices=[mode.value for mode in services.RotationMode],
        help_text="`planned`: requests carry a signature with each secret for 24 "
        "hours. `immediate`, after a leak: the old secret stops signing at once.",
    )


class RotatedSerializer(serializers.Serializer[services.Rotated]):
    secret = serializers.CharField(
        help_text="The new signing secret, in this answer only."
    )
    previous_valid_until = serializers.DateTimeField(
        allow_null=True,
        help_text="Until when requests are signed with the old secret too; null "
        "after an immediate rotation.",
    )


class DestinationPingSerializer(serializers.Serializer[Destination]):
    at = serializers.DateTimeField(source="last_ping_at")
    status_code = serializers.IntegerField(
        source="last_ping_status_code",
        allow_null=True,
        help_text="The receiver's HTTP status; null for mail and when none came.",
    )
    duration_ms = serializers.IntegerField(source="last_ping_ms")
    error = serializers.CharField(
        source="last_ping_error",
        help_text="Empty when it was taken; else a code (`timeout`, "
        "`blocked_address`, `cannot_decrypt`, ...) or the status refused.",
    )
    confirmed_by = serializers.SerializerMethodField(
        help_text="Who took it: `receiver` (a webhook's or Slack's 2xx) or `relay` "
        "(the mail relay accepted it, which says nothing of the mailbox); null when "
        "it was not taken."
    )

    def get_confirmed_by(self, destination: Destination) -> ConfirmedBy | None:
        taken = ping.accepted(destination)
        return STRATEGIES[destination.type].confirmed_by if taken else None


class DestinationHealthSerializer(serializers.Serializer[Destination]):
    state = serializers.SerializerMethodField(
        help_text="`working`: the last attempt or test was taken; `failing`: it was "
        "not; `untested`: Pulse has sent it nothing yet."
    )
    since = serializers.DateTimeField(
        source="health_since",
        allow_null=True,
        help_text="Since when it has been in this state.",
    )
    observed_at = serializers.DateTimeField(
        source="last_outcome_at",
        allow_null=True,
        help_text="When the last attempt or test was made.",
    )
    reason = serializers.SerializerMethodField(
        help_text="Failing only, null otherwise: the code of the last failure, as a "
        "delivery's `reason` or an attempt's `error`."
    )

    def get_state(self, destination: Destination) -> Health:
        if destination.last_outcome == Observed.OK:
            return Health.WORKING
        if destination.last_outcome == Observed.FAILED:
            return Health.FAILING
        return Health.UNTESTED

    def get_reason(self, destination: Destination) -> str | None:
        failing = destination.last_outcome == Observed.FAILED
        return destination.last_outcome_reason if failing else None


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
    last_ping = serializers.SerializerMethodField(
        help_text="The last test sent to it (POST .../ping/); null before the first."
    )
    health = DestinationHealthSerializer(
        source="*",
        read_only=True,
        help_text="What the last delivery attempt or test to it came to.",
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
            "status",
            "status_reason",
            "secret_created_at",
            "created_at",
            "last_ping",
            "health",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "id": {"help_text": _HELP["id"]},
            "status_reason": {"help_text": _HELP["status_reason"]},
            "secret_created_at": {"help_text": _HELP["secret_created_at"]},
        }

    @extend_schema_field(DestinationPingSerializer(allow_null=True))
    def get_last_ping(self, destination: Destination) -> dict[str, Any] | None:
        if destination.last_ping_at is None:
            return None
        return dict(DestinationPingSerializer(destination).data)


class NewDestinationSerializer(DestinationSerializer):
    """The destination just made and, for a webhook, its signing secret: shown in
    this answer only."""

    secret = serializers.SerializerMethodField(
        help_text="Webhook only, null otherwise: the secret its requests are signed "
        "with, as a Standard Webhooks library takes it. Pulse keeps it sealed and never "
        "shows it again: store it now."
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


class RotationInProgressSerializer(serializers.Serializer[Any]):
    """The 409 of a second planned rotation while the first is under way."""

    detail = serializers.CharField()
    code = serializers.CharField(help_text="`rotation_in_progress`.")
    previous_valid_until = serializers.DateTimeField(
        help_text="Until when requests are signed with the old secret too: another "
        "planned rotation can begin then, or once that one is ended."
    )


# --- the delivery log (docs/adr/0063) --------------------------------------------------

KIND = r"^[a-z][a-z0-9_.]{0,63}$"
NOT_A_TIME = "A time as 2026-12-14T10:00:00Z, with its offset."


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


class DeliveryFilterSerializer(serializers.Serializer[Any]):
    """Validates the query string of GET /deliveries/, given as a plain dict."""

    destination = serializers.IntegerField(
        min_value=1,
        max_value=2**63 - 1,
        required=False,
        help_text="A destination's `id`: its deliveries only.",
    )
    status = serializers.ChoiceField(
        choices=DeliveryStatus.choices,
        required=False,
        help_text="`failed`, `expired` and `skipped` are what was not sent.",
    )
    kind = serializers.RegexField(
        KIND,
        required=False,
        error_messages={"invalid": "A kind, as `incident.opened`."},
        help_text="What it announces, as `incident.opened`.",
    )

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        # `from` is a Python keyword, so these two cannot be class attributes.
        fields = super().get_fields()
        fields["from"] = AwareDateTimeField(
            source="since",
            required=False,
            help_text="Made at or after this time, with its offset.",
        )
        fields["to"] = AwareDateTimeField(
            source="until",
            required=False,
            help_text="Made before this time, with its offset.",
        )
        return fields

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "since" in attrs and "until" in attrs and attrs["since"] >= attrs["until"]:
            raise serializers.ValidationError({"to": ["Must be later than `from`."]})
        return attrs


_DELIVERY_HELP = {
    "id": "`/t/<slug>/deliveries/<id>/`.",
    "delivery_id": "Sent as `webhook-id` with every attempt; it never changes.",
    "event_id": "The notification's id, the same for every destination told of it.",
    "notification_id": "The notification it delivers: one per event, to every "
    "destination told.",
    "kind": "What it announces, as `incident.opened`.",
    "monitor_id": "The monitor it is about, still given once a purge removed the "
    'monitor (then shown as "deleted monitor <id>"); null for a notification about '
    "no monitor.",
    "content_purged_at": "When a purge of its monitor removed what it said: its "
    "error texts and where each attempt went are blank from then, and it is never "
    "sent again. null otherwise.",
    "status": "`pending` (waiting for its next attempt), `sending`, `sent`, "
    "`failed`, `expired` (not sent in time) or `skipped` (cancelled).",
    "reason": "Why it was not sent, a code: set for `failed`, `expired` and "
    "`skipped`, blank otherwise. Values may be added.",
    "attempts": "Every attempt it had, over every cycle.",
    "last_status_code": "The last attempt's HTTP status or SMTP reply code.",
    "last_error": "The last attempt's error: a code or a status, never the "
    "receiver's words, except a relay's reply to an email with every address "
    "replaced.",
    "confirmed_by": "Who accepted it, once `sent`: `receiver` (the webhook or "
    "Slack answered 2xx) or `relay` (the mail relay took it; whether the mailbox "
    "got it is never known). null otherwise.",
    "next_attempt_at": "While `pending`: when it is tried next. It may be after "
    "`retry_until`: the receiver asked to wait longer, the organization's "
    "attempts or mails for the hour are used up, Pulse cannot send mail just "
    "now, or the workers sending it died. null otherwise.",
    "retry_until": "While waiting and once tried: when its retry window ends; an "
    "attempt failing after that ends it `failed`.",
    "expires_at": "While waiting: when it is given up as `expired`, if no attempt "
    "starts before.",
    "fallback": "Whether it went to a fallback destination. Always false: fallback "
    "routes are not built yet.",
}


class DeliveryDestinationSerializer(serializers.ModelSerializer[Destination]):
    layer = serializers.CharField(
        source="scope", read_only=True, help_text=_HELP["layer"]
    )

    class Meta:
        model = Destination
        fields = ["id", "name", "layer", "type"]
        read_only_fields: list[Any] = fields


class DeliverySerializer(serializers.ModelSerializer[Delivery]):
    """One delivery of the log, read through notifications.log."""

    delivery_id = serializers.UUIDField(
        source="public_id", read_only=True, help_text=_DELIVERY_HELP["delivery_id"]
    )
    event_id = serializers.UUIDField(
        source="notification.public_id",
        read_only=True,
        help_text=_DELIVERY_HELP["event_id"],
    )
    notification_id = serializers.IntegerField(
        read_only=True, help_text=_DELIVERY_HELP["notification_id"]
    )
    kind = serializers.CharField(
        source="notification.kind", read_only=True, help_text=_DELIVERY_HELP["kind"]
    )
    monitor_id = serializers.SerializerMethodField(
        help_text=_DELIVERY_HELP["monitor_id"]
    )
    destination = DeliveryDestinationSerializer(read_only=True)
    # A string, not an enum: blank while it is not ended unsent, and codes may be added.
    reason = serializers.CharField(read_only=True, help_text=_DELIVERY_HELP["reason"])
    confirmed_by = serializers.SerializerMethodField(
        help_text=_DELIVERY_HELP["confirmed_by"]
    )
    next_attempt_at = serializers.SerializerMethodField(
        help_text=_DELIVERY_HELP["next_attempt_at"]
    )
    retry_until = serializers.SerializerMethodField(
        help_text=_DELIVERY_HELP["retry_until"]
    )
    expires_at = serializers.SerializerMethodField(
        help_text=_DELIVERY_HELP["expires_at"]
    )
    fallback = serializers.SerializerMethodField(help_text=_DELIVERY_HELP["fallback"])
    content_purged_at = serializers.DateTimeField(
        source="notification.content_purged_at",
        read_only=True,
        allow_null=True,
        help_text=_DELIVERY_HELP["content_purged_at"],
    )

    class Meta:
        model = Delivery
        fields = [
            "id",
            "delivery_id",
            "event_id",
            "notification_id",
            "kind",
            "monitor_id",
            "destination",
            "status",
            "reason",
            "attempts",
            "last_status_code",
            "last_error",
            "created_at",
            "sent_at",
            "confirmed_by",
            "next_attempt_at",
            "retry_until",
            "expires_at",
            "fallback",
            "content_purged_at",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            name: {"help_text": text}
            for name, text in _DELIVERY_HELP.items()
            if name
            in {
                "id",
                "status",
                "attempts",
                "last_status_code",
                "last_error",
            }
        }

    @extend_schema_field(
        serializers.ChoiceField(
            choices=[by.value for by in ConfirmedBy], allow_null=True
        )
    )
    def get_confirmed_by(self, delivery: Delivery) -> str | None:
        return log.confirmed_by(delivery)

    def get_monitor_id(self, delivery: Delivery) -> int | None:
        return log.monitor_id(delivery)

    def get_next_attempt_at(self, delivery: Delivery) -> datetime | None:
        return log.next_attempt_at(delivery)

    def get_retry_until(self, delivery: Delivery) -> datetime | None:
        return log.retry_until(delivery)

    def get_expires_at(self, delivery: Delivery) -> datetime | None:
        return log.expires_at(delivery)

    def get_fallback(self, delivery: Delivery) -> bool:
        return False


class AttemptSerializer(serializers.ModelSerializer[DeliveryAttempt]):
    """One attempt, its result written once. Its target as the destination shows it:
    `url` for a webhook or Slack, `to` for email, the other null."""

    url = serializers.SerializerMethodField(
        help_text="Webhook and Slack: where it went, as the destination shows its "
        "URL. null for email."
    )
    to = serializers.SerializerMethodField(
        help_text="Email: the address it went to. null for the other types."
    )

    class Meta:
        model = DeliveryAttempt
        fields = [
            "number",
            "started_at",
            "finished_at",
            "outcome",
            "status_code",
            "error",
            "duration_ms",
            "url",
            "to",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "number": {"help_text": "1 for its first; numbers go on across cycles."},
            "finished_at": {"help_text": "null while it runs."},
            "outcome": {
                "help_text": "`sent`; `rejected` (an answer that refuses); `error` "
                "(no answer, or one to try again); `blocked` (the address may not be "
                "reached, nothing sent); `lease_lost` (the worker never said); null "
                "while it runs."
            },
            "status_code": {"help_text": "The HTTP status or SMTP reply code."},
            "error": {"help_text": _DELIVERY_HELP["last_error"]},
        }

    def get_url(self, attempt: DeliveryAttempt) -> str | None:
        return self._target(attempt, "url")

    def get_to(self, attempt: DeliveryAttempt) -> str | None:
        return self._target(attempt, "to")

    @staticmethod
    def _target(attempt: DeliveryAttempt, field: str) -> str | None:
        shown_in = log.target_field(attempt.delivery.destination)
        return attempt.target_shown if shown_in == field else None


class CycleSerializer(serializers.Serializer[Any]):
    """The attempts between two manual retries, and how they ended."""

    first_attempt = serializers.IntegerField(
        allow_null=True, help_text="Its first attempt's `number`; null if it had none."
    )
    last_attempt = serializers.IntegerField(
        allow_null=True, help_text="Its last attempt's `number`; null if it had none."
    )
    ended_status = serializers.ChoiceField(
        choices=[status.value for status in ENDED],
        allow_null=True,
        help_text="How it ended; null while it runs.",
    )
    reason = serializers.CharField(help_text=_DELIVERY_HELP["reason"])
    error = serializers.CharField(help_text=_DELIVERY_HELP["last_error"])
    retried_by = serializers.CharField(
        allow_null=True,
        help_text="Who sent it again after this cycle: an email, or `system` for an "
        "incident's ending sent again with its opening. null for the last one, and "
        "once a purge stripped the delivery.",
    )
    retried_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When it was sent again after this cycle; null for the last one.",
    )


class DeliveryDetailSerializer(DeliverySerializer):
    attempt_list = AttemptSerializer(
        source="attempt_rows",
        many=True,
        read_only=True,
        help_text="Every attempt, in number order. `attempts` is how many.",
    )
    cycles = serializers.SerializerMethodField(
        help_text="Oldest first. A manual retry ends a cycle and starts the next; "
        "the last is the one running, or the one it ended with."
    )

    class Meta(DeliverySerializer.Meta):
        fields = [*DeliverySerializer.Meta.fields, "attempt_list", "cycles"]
        read_only_fields: list[Any] = fields

    @extend_schema_field(CycleSerializer(many=True))
    def get_cycles(self, delivery: Delivery) -> list[dict[str, Any]]:
        return cast(
            list[dict[str, Any]],
            CycleSerializer(log.cycles_of(delivery), many=True).data,
        )


class DeliveryRetriedSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField(help_text="The delivery sent again.")
    status = serializers.ChoiceField(
        choices=[DeliveryStatus.PENDING.value],
        help_text="`pending`: queued for its first attempt of a new cycle.",
    )


# core.pagination.BeforeIdPagination.
class DeliveryPageSerializer(serializers.Serializer[Any]):
    next = serializers.URLField(
        allow_null=True, help_text="null on the last page. Follow it until then."
    )
    results = DeliverySerializer(many=True)
