from typing import Any

from rest_framework import serializers

from .models import Membership


class MembershipSerializer(serializers.ModelSerializer[Membership]):
    """An organization as one of its members sees it: which, and their role there."""

    slug = serializers.CharField(source="organization.slug")
    name = serializers.CharField(source="organization.name")

    class Meta:
        model = Membership
        fields = ["slug", "name", "role"]
        read_only_fields: list[Any] = fields


class OrganizationSerializer(MembershipSerializer):
    """The caller's organization: the same three, and when it was created."""

    created_at = serializers.DateTimeField(
        source="organization.created_at", read_only=True
    )

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at"]
        read_only_fields: list[Any] = fields
