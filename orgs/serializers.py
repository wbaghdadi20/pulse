from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import Membership


@extend_schema_field(
    {
        "type": "array",
        "items": {"type": "string", "example": "https://status.acme.example"},
        "description": (
            "The websites whose pages may read the status API (CORS): each exactly "
            "as a browser sends it in `Origin`, scheme and host, a port only if it "
            "is not the default one."
        ),
    }
)
class OriginsField(serializers.JSONField):
    """Any JSON here: orgs/origins.py says which lists are valid. Documented as the
    list of strings it has to be."""


class MembershipSerializer(serializers.ModelSerializer[Membership]):
    """An organization you are a member of, and your role there."""

    slug = serializers.CharField(source="organization.slug")
    name = serializers.CharField(source="organization.name")

    class Meta:
        model = Membership
        fields = ["slug", "name", "role"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "role": {
                "help_text": "Yours there. `owner`: one per organization, may do "
                "everything. `admin`: everything but inviting, promoting, demoting "
                "or removing admins, transferring ownership, and deleting or "
                "restoring the organization. `member`: creates monitors and "
                "reaches only those assigned to them."
            }
        }


class OrganizationSerializer(MembershipSerializer):
    """The organization as you see it: your role, when it was created, its settings."""

    created_at = serializers.DateTimeField(source="organization.created_at")
    status_origins = OriginsField(source="organization.status_origins")

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at", "status_origins"]
        read_only_fields: list[Any] = fields


class OrganizationChangeSerializer(serializers.Serializer[None]):
    """What can change. Anything else sent, `slug` or `name`, is ignored."""

    # Any JSON: what makes a list of origins valid is orgs/origins.py's, in the service.
    status_origins = OriginsField()
