from typing import Any

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from orgs.serializers import MemberSerializer, shown_email

from .models import NAME_MAX_LENGTH, Team, TeamMember


class TeamSummarySerializer(serializers.ModelSerializer[Team]):
    """A team, by its id and name."""

    class Meta:
        model = Team
        fields = ["id", "name"]
        read_only_fields: list[Any] = fields


class RosterEntrySerializer(serializers.ModelSerializer[TeamMember]):
    """Someone in the team, with their role in it."""

    id = serializers.IntegerField(
        source="membership_id",
        read_only=True,
        help_text="Their membership in this organization.",
    )
    email = serializers.SerializerMethodField(
        help_text="null once their account is gone."
    )
    added_at = serializers.DateTimeField(
        source="created_at", read_only=True, help_text="When they joined the team."
    )

    class Meta:
        model = TeamMember
        fields = ["id", "email", "role", "added_at"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "role": {"help_text": "`lead` or `member`: their role in this team."}
        }

    def get_email(self, entry: TeamMember) -> str | None:
        return shown_email(entry.membership)


# A team of services.list_teams() or get_team(): with `member_count` and `leads`.
class TeamSerializer(serializers.ModelSerializer[Team]):
    """A team of the organization: a group of its people that owns monitors."""

    members = serializers.IntegerField(
        source="member_count", read_only=True, help_text="How many people are in it."
    )
    leads = serializers.SerializerMethodField(
        help_text="Its leads, by email. `[]` for none."
    )

    class Meta:
        model = Team
        fields = ["id", "name", "members", "leads", "created_at"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "name": {"help_text": "Unique in the organization, ignoring case."}
        }

    @extend_schema_field(MemberSerializer(many=True))
    def get_leads(self, team: Team) -> Any:
        leads = [lead.membership for lead in team.leads]  # type: ignore[attr-defined]
        return MemberSerializer(leads, many=True).data


# Built by services.get_team().
class TeamDetailSerializer(TeamSerializer):
    """A team of the organization, and who is in it."""

    roster = RosterEntrySerializer(
        many=True, read_only=True, help_text="Everyone in the team, by email."
    )

    class Meta(TeamSerializer.Meta):
        fields = [*TeamSerializer.Meta.fields, "roster"]
        read_only_fields: list[Any] = fields


# POST /teams/ and PATCH /teams/<id>/. Named Team, so that their request schemas are
# TeamRequest and PatchedTeamRequest.
@extend_schema_serializer(component_name="Team")
class TeamWriteSerializer(serializers.Serializer[Any]):
    """What a team is created with, and what a change to one may send."""

    name = serializers.CharField(
        max_length=NAME_MAX_LENGTH,
        help_text="Unique in the organization, ignoring case. Spaces before and "
        "after it are dropped.",
    )


# DRF's LimitOffsetPagination.
class TeamPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `limit` and `offset`."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = TeamSerializer(many=True)
