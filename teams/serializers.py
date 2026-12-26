from typing import Any

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from core.serializers import WholeOnPatch
from monitors.models import (
    MAX_AVAILABILITY_TARGET,
    MAX_DEGRADED_LATENCY_MS,
    MIN_AVAILABILITY_TARGET,
)
from orgs.serializers import MemberSerializer, for_a_person, shown_email

from .models import NAME_MAX_LENGTH, Team, TeamMember, TeamRole

DEGRADED_LATENCY_HELP = (
    "The slow-response threshold of its monitors that set none of their own, in "
    "milliseconds: a correct answer slower than it is `degraded`, and a run of them "
    "opens a `latency` incident, alerted where availability incidents are. A "
    "monitor whose `timeout_s` × 1000 is not above it is never `degraded` by it. "
    "null: no default."
)
AVAILABILITY_TARGET_HELP = (
    "The team's availability target in percent, from 90 to 99.999 with at most 3 "
    "decimals: the reliability report says whether the mean availability of its "
    "monitors met it and how much of the error budget was used. Information, not a "
    "contractual SLA. Its monitors do not take it: each sets its own. null: none, "
    "the default."
)

AVAILABILITY_TARGET_FROM_HELP = (
    "The UTC day `availability_target` applies from: the day after it was set. Until "
    "then another change replaces "
    "it, and the target in force sent again cancels it. When `availability_target` is "
    "null, the first day without one; null when there never was one. The reliability "
    "report does not use these days yet: it judges every period by "
    "`availability_target`."
)
AVAILABILITY_TARGET_IN_FORCE_HELP = (
    "The target that applies today (UTC), in percent: `availability_target` once its "
    "day has come, the one before it until then. null: none."
)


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
        help_text="null to an API key, and once their account is gone."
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
        return shown_email(entry.membership, self.context)


# A team of services.list_teams() or get_team(): with `member_count` and `leads`.
class TeamSerializer(serializers.ModelSerializer[Team]):
    """A team of the organization: a group of its people that owns monitors."""

    members = serializers.IntegerField(
        source="member_count", read_only=True, help_text="How many people are in it."
    )
    leads = serializers.SerializerMethodField(
        help_text="Its leads: their membership ids, and their emails to a person. "
        "In email order to a person, in membership id order to an API key. `[]` for none."
    )

    # From target_history.dates().
    availability_target_from = serializers.DateField(
        read_only=True, allow_null=True, help_text=AVAILABILITY_TARGET_FROM_HELP
    )
    availability_target_in_force = serializers.DecimalField(
        max_digits=6,
        decimal_places=3,
        read_only=True,
        allow_null=True,
        help_text=AVAILABILITY_TARGET_IN_FORCE_HELP,
    )

    class Meta:
        model = Team
        fields = [
            "id",
            "name",
            "degraded_latency_ms",
            "availability_target",
            "availability_target_from",
            "availability_target_in_force",
            "members",
            "leads",
            "created_at",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "name": {"help_text": "Unique in the organization, ignoring case."},
            "degraded_latency_ms": {"help_text": DEGRADED_LATENCY_HELP},
            "availability_target": {"help_text": AVAILABILITY_TARGET_HELP},
        }

    @extend_schema_field(MemberSerializer(many=True))
    def get_leads(self, team: Team) -> Any:
        leads = [lead.membership for lead in team.leads]  # type: ignore[attr-defined]
        return MemberSerializer(leads, many=True, context=self.context).data

    def to_representation(self, instance: Team) -> dict[str, Any]:
        """People by email to a person, by membership id to anyone else: the order
        of their emails is something of their emails."""
        shown: dict[str, Any] = super().to_representation(instance)
        if not for_a_person(self.context):
            for people in ("leads", "roster"):
                if people in shown:
                    shown[people] = sorted(shown[people], key=lambda one: one["id"])
        return shown


# Built by services.get_team().
class TeamDetailSerializer(TeamSerializer):
    """A team of the organization, and who is in it."""

    roster = RosterEntrySerializer(
        many=True,
        read_only=True,
        help_text="Everyone in the team: their membership ids, and their emails to a "
        "person. In email order to a person, in membership id order to an API key.",
    )

    class Meta(TeamSerializer.Meta):
        fields = [*TeamSerializer.Meta.fields, "roster"]
        read_only_fields: list[Any] = fields


# POST /teams/. Named Team, so that its request schema is TeamRequest.
@extend_schema_serializer(component_name="Team")
class TeamWriteSerializer(serializers.Serializer[Any]):
    """What a team is created with."""

    name = serializers.CharField(
        max_length=NAME_MAX_LENGTH,
        help_text="Unique in the organization, ignoring case. Spaces before and "
        "after it are dropped.",
    )


TEAM_ROLE_HELP = (
    "`member`: creates and changes the team's monitors. `lead`: also publishes and "
    "deletes them, renames the team, sets its slow-response default and its "
    "availability target, and adds and removes its members. Only an admin or the "
    "owner makes or unmakes a lead."
)


@extend_schema_serializer(component_name="NewTeamMember")
class TeamMemberAddSerializer(serializers.Serializer[Any]):
    """Who to put in the team, and as what."""

    email = serializers.EmailField(
        max_length=254,
        help_text="An active member of this organization's email, in any case.",
    )
    role = serializers.ChoiceField(choices=TeamRole.choices, help_text=TEAM_ROLE_HELP)


@extend_schema_serializer(component_name="TeamRoleChange")
class TeamRoleChangeSerializer(WholeOnPatch, serializers.Serializer[Any]):
    """Their new role in the team."""

    role = serializers.ChoiceField(choices=TeamRole.choices, help_text=TEAM_ROLE_HELP)


# PATCH /teams/<id>/. Named Team too, so that its schema stays PatchedTeamRequest.
@extend_schema_serializer(component_name="Team")
class TeamChangeSerializer(TeamWriteSerializer):
    """What a change to a team may send."""

    degraded_latency_ms = serializers.IntegerField(
        min_value=1,
        max_value=MAX_DEGRADED_LATENCY_MS,
        allow_null=True,
        help_text=DEGRADED_LATENCY_HELP,
    )
    availability_target = serializers.DecimalField(
        max_digits=6,
        decimal_places=3,
        min_value=MIN_AVAILABILITY_TARGET,
        max_value=MAX_AVAILABILITY_TARGET,
        allow_null=True,
        help_text=AVAILABILITY_TARGET_HELP,
    )


# DRF's LimitOffsetPagination.
class TeamPageSerializer(serializers.Serializer[Any]):
    """A page asked for with `limit` and `offset`."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = TeamSerializer(many=True)
