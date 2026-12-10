from typing import Any

from rest_framework import serializers

from orgs.policy import KEY_RULES, KeyKind
from orgs.serializers import MemberSerializer
from teams.serializers import TeamSummarySerializer

from .models import (
    NAME_MAX_LENGTH,
    ORGANIZATION_KEY_ROLES,
    TEAM_KEY_ROLES,
    ApiKey,
    KeyRole,
)

LONGEST_EXPIRY_DAYS = KEY_RULES[KeyKind.SERVICE].longest_expiry.days
ROLE_HELP = (
    "An organization key (`team_id` null): `admin`, which changes everything in "
    "every team, or `member`, which reads everything. A team key: `lead` or "
    "`member` of that team, as a person with that role there. No key manages "
    "people or keys, whatever its role."
)


class ApiKeyCreateSerializer(serializers.Serializer[Any]):
    """The key to make: for the organization or one team, with a role of that
    scope."""

    name = serializers.CharField(
        max_length=NAME_MAX_LENGTH,
        help_text="What it is for, so you can tell keys apart. Need not be unique.",
    )
    team_id = serializers.IntegerField(
        allow_null=True,
        help_text="A team of this organization, for a team key; null for a key of "
        "the whole organization.",
    )
    role = serializers.ChoiceField(choices=KeyRole.choices, help_text=ROLE_HELP)
    expires_in_days = serializers.IntegerField(
        allow_null=True,
        min_value=1,
        max_value=LONGEST_EXPIRY_DAYS,
        help_text=f"It stops working this many days from now, 1 to "
        f"{LONGEST_EXPIRY_DAYS}; null: never.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["team_id"] is None and attrs["role"] not in ORGANIZATION_KEY_ROLES:
            raise serializers.ValidationError(
                {"role": "An organization key's role is admin or member."}
            )
        if attrs["team_id"] is not None and attrs["role"] not in TEAM_KEY_ROLES:
            raise serializers.ValidationError(
                {"role": "A team key's role is lead or member."}
            )
        return attrs


_KEY_FIELDS = ["id", "name", "prefix", "team", "role", "created_at", "expires_at"]
_KEY_HELP = {
    "id": {"help_text": "Revokes it: `DELETE /t/<slug>/api-keys/<id>/`."},
    "prefix": {
        "help_text": "The 8 characters after `pulse_key_`: they tell keys apart in "
        "lists and logs, and are not a secret."
    },
    "role": {"help_text": "Its role in the organization, or in its team."},
    "expires_at": {"help_text": "null: it never expires."},
}


class ApiKeySerializer(serializers.ModelSerializer[ApiKey]):
    """A key, never the key itself: it was shown once, when it was made."""

    team = TeamSummarySerializer(
        read_only=True,
        allow_null=True,
        help_text="Its team; null for an organization key.",
    )
    created_by = MemberSerializer(
        read_only=True,
        allow_null=True,
        help_text="Who made it; null if that membership is gone. The key works "
        "whoever made it.",
    )

    class Meta:
        model = ApiKey
        fields = [*_KEY_FIELDS, "created_by", "last_used_at", "revoked_at"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            **_KEY_HELP,
            "last_used_at": {
                "help_text": "When a request last used it, to the minute; null: never."
            },
            "revoked_at": {"help_text": "null while it is not revoked."},
        }


class NewApiKeySerializer(serializers.ModelSerializer[ApiKey]):
    """The key just made, and the key itself: shown in this answer only."""

    team = TeamSummarySerializer(
        read_only=True,
        allow_null=True,
        help_text="Its team; null for an organization key.",
    )
    key = serializers.SerializerMethodField(
        help_text="Send it as `Authorization: Bearer <key>`. Pulse keeps only its "
        "hash, so it cannot be shown again: store it now."
    )

    class Meta:
        model = ApiKey
        fields = [*_KEY_FIELDS, "key"]
        read_only_fields: list[Any] = fields
        extra_kwargs = _KEY_HELP

    def get_key(self, key: ApiKey) -> str:
        secret: str = self.context["secret"]
        return secret


class ApiKeyQuerySerializer(serializers.Serializer[Any]):
    revoked = serializers.BooleanField(
        default=False, help_text="`true` lists the revoked keys too."
    )


# DRF's LimitOffsetPagination, for GET /t/<slug>/api-keys/.
class ApiKeyPageSerializer(serializers.Serializer[Any]):
    """A page of keys, newest first."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ApiKeySerializer(many=True)
