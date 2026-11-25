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
    """The caller's organization: the same three, when it was created, its settings."""

    created_at = serializers.DateTimeField(source="organization.created_at")
    status_origins = serializers.JSONField(source="organization.status_origins")

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at", "status_origins"]
        read_only_fields: list[Any] = fields


class OrganizationChangeSerializer(serializers.Serializer[None]):
    """What PATCH /t/<slug>/ may change; anything else sent, `slug` or `name`, is
    ignored."""

    # Any JSON: what makes a list of origins valid is orgs/origins.py's, in the service.
    status_origins = serializers.JSONField()
