from typing import Any

from rest_framework import serializers

from .models import Membership
from .tenancy import current_schema


def shown_email(membership: Membership) -> str | None:
    """The member's email; None once their account is gone, and for a membership of
    another organization, which a tenant row could hold by mistake (docs/adr/0026)."""
    if membership.user is None or (
        membership.organization.schema_name != current_schema()
    ):
        return None
    return membership.user.email


class MemberSerializer(serializers.ModelSerializer[Membership]):
    """A member of this organization."""

    email = serializers.SerializerMethodField(
        help_text="null once their account is gone."
    )

    class Meta:
        model = Membership
        fields = ["id", "email"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {"id": {"help_text": "Their membership in this organization."}}

    def get_email(self, membership: Membership) -> str | None:
        return shown_email(membership)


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
        extra_kwargs = {
            "role": {
                "help_text": "Yours there. `owner`, one per organization, and "
                "`admin`: every monitor and team. `member`: reads everything, and "
                "changes the monitors of the teams they are in, by their role in "
                "each (`GET /t/<slug>/teams/<id>/`)."
            }
        }


class OrganizationSerializer(MembershipSerializer):
    """The organization as you see it: its public id, slug and name, your role, and
    when it was created."""

    created_at = serializers.DateTimeField(
        source="organization.created_at", read_only=True
    )

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at"]
        read_only_fields: list[Any] = fields
