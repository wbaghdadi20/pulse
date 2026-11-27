from typing import Any

from rest_framework import serializers

from .models import Membership


class MembershipSerializer(serializers.ModelSerializer[Membership]):
    """An organization you are a member of, and your role there."""

    organization_id = serializers.UUIDField(
        source="organization.public_id",
        help_text="The organization's public id: it never changes and is never "
        "given to another organization. A slug may be, once its organization is "
        "gone, so a script that stores one should store this too and compare it "
        "before acting.",
    )
    slug = serializers.CharField(source="organization.slug")
    name = serializers.CharField(source="organization.name")

    class Meta:
        model = Membership
        fields = ["organization_id", "slug", "name", "role"]
        read_only_fields: list[Any] = fields


class OrganizationSerializer(MembershipSerializer):
    """The organization as you see it: its public id, slug and name, your role, and
    when it was created."""

    created_at = serializers.DateTimeField(
        source="organization.created_at", read_only=True
    )

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at"]
        read_only_fields: list[Any] = fields
