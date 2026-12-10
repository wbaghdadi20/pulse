from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.serializers import WholeOnPatch
from teams.models import TeamMember

from .models import INVITE_ROLES, Invite, Membership
from .tenancy import current_schema

# An invite's token is 43 characters; anything far longer is not one.
MAX_TOKEN_LENGTH = 128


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


class YourTeamSerializer(serializers.ModelSerializer[TeamMember]):
    """A team you are in, and your role in it."""

    id = serializers.IntegerField(
        source="team_id",
        read_only=True,
        help_text="The team's id: `GET /t/<slug>/teams/<id>/`.",
    )
    name = serializers.CharField(source="team.name", read_only=True)

    class Meta:
        model = TeamMember
        fields = ["id", "name", "role"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "role": {"help_text": "`lead` or `member`: yours in this team."}
        }


# Its context holds `teams`: teams.services.teams_of() the membership.
class OrganizationSerializer(MembershipSerializer):
    """The organization as you see it: its public id, slug and name, your role and
    your teams, and when it was created."""

    created_at = serializers.DateTimeField(
        source="organization.created_at", read_only=True
    )
    teams = serializers.SerializerMethodField(
        help_text="The teams you are in, by name, with your role in each. `[]` for "
        "none."
    )

    class Meta(MembershipSerializer.Meta):
        fields = [*MembershipSerializer.Meta.fields, "created_at", "teams"]
        read_only_fields: list[Any] = fields

    @extend_schema_field(YourTeamSerializer(many=True))
    def get_teams(self, membership: Membership) -> Any:
        return YourTeamSerializer(self.context["teams"], many=True).data


INVITE_ROLE_HELP = (
    "`admin`: changes everything in every team, and invites members; inviting an "
    "admin is the owner's. `member`: reads everything, and changes the monitors of "
    "the teams a lead or an admin adds them to; in no team at first."
)


class InviteCreateSerializer(serializers.Serializer[Any]):
    """Who to invite, and as what."""

    email = serializers.EmailField(
        max_length=254,
        help_text="The invitee's email: their account must have exactly this one, "
        "in any case.",
    )
    role = serializers.ChoiceField(choices=INVITE_ROLES, help_text=INVITE_ROLE_HELP)


class InviteSerializer(serializers.ModelSerializer[Invite]):
    """A pending invite: not used, revoked or expired. Never its token."""

    created_by = serializers.EmailField(
        source="created_by.email",
        allow_null=True,
        read_only=True,
        help_text="Who made it; null once that account is gone.",
    )

    class Meta:
        model = Invite
        fields = ["id", "email", "role", "created_at", "expires_at", "created_by"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "id": {"help_text": "Revokes it: `DELETE /t/<slug>/invites/<id>/`."},
            "role": {"help_text": "What joining by it makes you."},
            "expires_at": {"help_text": "7 days after it was made."},
        }


class NewInviteSerializer(serializers.Serializer[Any]):
    """The invite just made, and its token: shown in this answer only."""

    id = serializers.IntegerField(source="invite.id")
    email = serializers.EmailField(source="invite.email")
    role = serializers.ChoiceField(source="invite.role", choices=INVITE_ROLES)
    token = serializers.CharField(
        help_text="Hand it to the invitee yourself: Pulse sends no email and keeps "
        "only its hash, so it cannot be shown again. It works once, for 7 days, for "
        "this email only."
    )
    created_at = serializers.DateTimeField(source="invite.created_at")
    expires_at = serializers.DateTimeField(source="invite.expires_at")


# DRF's LimitOffsetPagination, for GET /t/<slug>/invites/.
class InvitePageSerializer(serializers.Serializer[Any]):
    """A page of pending invites, newest first."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = InviteSerializer(many=True)


class InviteTokenSerializer(serializers.Serializer[Any]):
    """An invite's token, as its inviter handed it over."""

    token = serializers.CharField(
        max_length=MAX_TOKEN_LENGTH,
        trim_whitespace=False,
        help_text="From the answer to `POST /t/<slug>/invites/`.",
    )


class OrganizationMemberSerializer(serializers.ModelSerializer[Membership]):
    """A person in the organization, their role there, and who invited them."""

    email = serializers.EmailField(source="user.email", read_only=True)
    joined_at = serializers.DateTimeField(source="created_at", read_only=True)
    invited_by = serializers.EmailField(
        source="invited_by.email",
        allow_null=True,
        read_only=True,
        help_text="Who made the invite they joined by; null for the owner who "
        "signed up, or once that account is gone.",
    )

    class Meta:
        model = Membership
        fields = ["id", "email", "role", "joined_at", "invited_by"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "id": {
                "help_text": "Their membership in this organization: `PATCH "
                "/t/<slug>/members/<id>/` changes its role."
            },
            "role": {"help_text": "`owner` (one), `admin` or `member`."},
        }


# DRF's LimitOffsetPagination, for GET /t/<slug>/members/.
class OrganizationMemberPageSerializer(serializers.Serializer[Any]):
    """A page of members, by id."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = OrganizationMemberSerializer(many=True)


class RoleChangeSerializer(WholeOnPatch, serializers.Serializer[Any]):
    """The member's new role. `owner` is refused: ownership moves only by a
    transfer."""

    role = serializers.ChoiceField(
        choices=INVITE_ROLES,
        help_text="`admin`: changes everything in every team, and invites "
        "members. `member`: reads everything, and changes the monitors of the teams "
        "they are in. Their teams and team roles stay as they are.",
    )


class OwnershipTransferSerializer(serializers.Serializer[Any]):
    """Who the organization goes to."""

    membership_id = serializers.IntegerField(
        help_text="Their `id` in `GET /t/<slug>/members/`: another active admin of "
        "this organization."
    )
