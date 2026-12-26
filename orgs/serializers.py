from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from rest_framework import serializers

from core.serializers import WholeOnPatch
from teams.models import TeamMember

from .models import (
    INVITE_ROLES,
    Invite,
    InviteMailStatus,
    Membership,
    MembershipRole,
    Organization,
)
from .permissions import current_key
from .tenancy import current_schema

# An invite's token is 43 characters; anything far longer is not one.
MAX_TOKEN_LENGTH = 128


def for_a_person(context: Mapping[str, Any]) -> bool:
    """Whether the answer is a person's. Not to an API key, which never reads people
    (docs/adr/0039), and not without a request in `context`."""
    request = context.get("request")
    return request is not None and current_key(request) is None


def shown_email(membership: Membership, context: Mapping[str, Any]) -> str | None:
    """The member's email, to a person (`for_a_person`); None once their account is
    gone, and for a membership of another organization, which a tenant row could
    hold by mistake (docs/adr/0026)."""
    if not for_a_person(context):
        return None
    if membership.user is None or (
        membership.organization.schema_name != current_schema()
    ):
        return None
    return membership.user.email


class MemberSerializer(serializers.ModelSerializer[Membership]):
    """A member of this organization."""

    email = serializers.SerializerMethodField(
        help_text="null to an API key, and once their account is gone."
    )

    class Meta:
        model = Membership
        fields = ["id", "email"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {"id": {"help_text": "Their membership in this organization."}}

    def get_email(self, membership: Membership) -> str | None:
        return shown_email(membership, self.context)


ORGANIZATION_ID_HELP = (
    "The organization's public id: it never changes and is never given to another "
    "organization. A slug may be, once its organization is gone, so a script that "
    "stores one should store this too and compare it before acting."
)
ROLE_HELP = (
    "Yours there. `owner`, one per organization, and `admin`: every monitor and team. "
    "`member`: reads everything, and changes the monitors of the teams they are in, "
    "by their role in each (`GET /t/<slug>/teams/<id>/`)."
)


class MembershipSerializer(serializers.ModelSerializer[Membership]):
    """An organization you are a member of, and your role there."""

    organization_id = serializers.UUIDField(
        source="organization.public_id", help_text=ORGANIZATION_ID_HELP
    )
    slug = serializers.CharField(source="organization.slug")
    name = serializers.CharField(source="organization.name")

    class Meta:
        model = Membership
        fields = ["organization_id", "slug", "name", "role"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {"role": {"help_text": ROLE_HELP}}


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


if TYPE_CHECKING:
    from apikeys.models import ApiKey


class OrganizationWarning(TypedDict):
    code: str
    detail: str


NO_DEFAULT_DESTINATION: OrganizationWarning = {
    "code": "no_default_destination",
    "detail": "Alerts that match no route are not delivered.",
}


@dataclass(frozen=True)
class AsSeen:
    """The organization as its caller sees it: their role there, none for a team
    key, their places in teams, and what everyone in it should know."""

    organization: Organization
    role: str | None
    teams: Sequence[TeamMember]
    warnings: Sequence[OrganizationWarning]

    @classmethod
    def by_member(
        cls,
        membership: Membership,
        teams: Iterable[TeamMember],
        warnings: Sequence[OrganizationWarning],
    ) -> AsSeen:
        """`teams`: teams.services.teams_of() the membership."""
        return cls(membership.organization, membership.role, list(teams), warnings)

    @classmethod
    def by_key(
        cls,
        organization: Organization,
        key: ApiKey,
        warnings: Sequence[OrganizationWarning],
    ) -> AsSeen:
        if key.team is None:
            return cls(organization, key.role, [], warnings)
        # The key's one place, as a team member's would read: never saved.
        place = TeamMember(team=key.team, role=key.role)
        return cls(organization, None, [place], warnings)


class DeletedOrganizationSerializer(serializers.ModelSerializer[Organization]):
    """The organization just deleted, and until when its owner may restore it."""

    organization_id = serializers.UUIDField(
        source="public_id", help_text=ORGANIZATION_ID_HELP
    )
    # Never null here: only the release after a purge clears it.
    slug = serializers.CharField(read_only=True)

    class Meta:
        model = Organization
        fields = ["organization_id", "slug", "name", "deleted_at", "purge_after"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "deleted_at": {
                "help_text": "When it was deleted, on the database's clock."
            },
            "purge_after": {
                "help_text": "Until then its owner may restore it, with `POST "
                "/me/organizations/<slug>/restore`; after it, nobody can."
            },
        }


class OrganizationWarningSerializer(serializers.Serializer[OrganizationWarning]):
    """Something in the organization that needs an owner or admin."""

    code = serializers.CharField(
        help_text="`no_default_destination`: no active destination has an enabled "
        "route without filters, so an alert that matches no other route goes to "
        "nobody. Values may be added."
    )
    detail = serializers.CharField(help_text="The same in words.")


class OrganizationSerializer(serializers.Serializer[AsSeen]):
    """The organization as you see it: its public id, slug and name, your role and
    your teams, when it was created, and its warnings."""

    organization_id = serializers.UUIDField(
        source="organization.public_id", read_only=True, help_text=ORGANIZATION_ID_HELP
    )
    slug = serializers.CharField(source="organization.slug", read_only=True)
    name = serializers.CharField(source="organization.name", read_only=True)
    role = serializers.ChoiceField(
        choices=MembershipRole.choices,
        allow_null=True,
        read_only=True,
        help_text=ROLE_HELP
        + " An API key's role here; null for a team key, whose role is in `teams`.",
    )
    created_at = serializers.DateTimeField(
        source="organization.created_at", read_only=True
    )
    teams = YourTeamSerializer(
        many=True,
        read_only=True,
        help_text="The teams you are in, by name, with your role in each. `[]` for "
        "none.",
    )
    warnings = OrganizationWarningSerializer(
        many=True,
        read_only=True,
        help_text="What needs an owner or admin; every member and API key sees it. "
        "`[]` for none.",
    )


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


MAIL_STATUS_HELP = (
    "Where its newest mail is. `queued`: waiting to go, or being retried. `sent`: "
    "the mail relay took it, which says nothing of the inbox. `refused`: the relay "
    "refused the address for good. `not_sent`: no mail goes for it: Pulse sends no "
    "mail (hand the token over yourself), or the retries ran out. Resend or revoke "
    "an invite that is `refused` or `not_sent`."
)


class InviteSerializer(serializers.ModelSerializer[Invite]):
    """A pending invite: not used, revoked or expired. Never its token."""

    created_by = serializers.EmailField(
        source="created_by.email",
        allow_null=True,
        read_only=True,
        help_text="Who made it; null once that account is gone.",
    )
    # Pairs, not INVITE_ROLES: the schema keeps its InviteRoleEnum.
    role = serializers.ChoiceField(
        choices=[(r.value, r.label) for r in INVITE_ROLES],
        read_only=True,
        help_text="What joining by it makes you.",
    )

    class Meta:
        model = Invite
        fields = [
            "id",
            "email",
            "role",
            "created_at",
            "expires_at",
            "created_by",
            "mail_status",
        ]
        read_only_fields: list[Any] = fields
        extra_kwargs = {
            "id": {
                "help_text": "Revokes it: `DELETE /t/<slug>/invites/<id>/`; mails "
                "it again: `POST /t/<slug>/invites/<id>/resend/`."
            },
            "expires_at": {"help_text": "7 days after it was made or last resent."},
            "mail_status": {"help_text": MAIL_STATUS_HELP},
        }


class NewInviteSerializer(serializers.Serializer[Any]):
    """The invite just made. Its token only when Pulse sends no mail, and only in
    this answer; null otherwise."""

    id = serializers.IntegerField(source="invite.id")
    email = serializers.EmailField(source="invite.email")
    role = serializers.ChoiceField(source="invite.role", choices=INVITE_ROLES)
    token = serializers.CharField(
        allow_null=True,
        help_text="Only when Pulse sends no mail: hand it to the invitee yourself. "
        "Pulse keeps only its hash, so it cannot be shown again. It works once, for 7 "
        "days, for this email only. Null when Pulse sends mail: the invitee gets it "
        "by mail.",
    )
    created_at = serializers.DateTimeField(source="invite.created_at")
    expires_at = serializers.DateTimeField(source="invite.expires_at")
    mail_status = serializers.ChoiceField(
        source="invite.mail_status",
        choices=InviteMailStatus.choices,
        help_text=MAIL_STATUS_HELP,
    )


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
