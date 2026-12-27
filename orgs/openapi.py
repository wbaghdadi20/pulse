"""The OpenAPI description of /me/organizations, /invites/accept, /t/<slug>/, and its
invites, members and ownership."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)

from core import openapi

from . import slugs
from .organization_warnings import NO_ACTIVE_DESTINATION
from .serializers import (
    DeletedOrganizationSerializer,
    InviteCreateSerializer,
    InvitePageSerializer,
    InviteSerializer,
    InviteTokenSerializer,
    MembershipSerializer,
    NewInviteSerializer,
    OrganizationMemberPageSerializer,
    OrganizationMemberSerializer,
    OrganizationSerializer,
    OwnershipTransferSerializer,
    RoleChangeSerializer,
)

SAME_404 = (
    "No such organization, or the caller is not a member of it: both answer the "
    "same status, body and headers."
)
NOT_FOUND = openapi.error(SAME_404, not_found="Not found.")

SLUG = OpenApiParameter(
    "slug",
    {
        "type": "string",
        "minLength": slugs.MIN_LENGTH,
        "maxLength": slugs.MAX_LENGTH,
        "pattern": f"^{slugs.PATTERN.pattern}$",
    },
    OpenApiParameter.PATH,
    description=(
        "The organization's slug, its short name: "
        f"{slugs.MIN_LENGTH} to {slugs.MAX_LENGTH} lowercase letters, digits and "
        "single hyphens, starting with a letter. An organization that does not "
        "exist and one the caller is not a member of answer the same 404."
    ),
    examples=[OpenApiExample("acme", value="acme")],
)

# What every /t/<slug>/ operation that needs a token adds.
TENANT_PARAMETERS = [SLUG, *openapi.TOKEN_PARAMETERS]
TENANT_ERRORS = {**openapi.TENANT_TOKEN_ERRORS, 404: NOT_FOUND}


ACME_ID = "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07"
ACME = {
    "organization_id": ACME_ID,
    "slug": "acme",
    "name": "Acme",
    "role": "owner",
    "created_at": "2026-11-25T09:00:00Z",
    "teams": [
        {"id": 3, "name": "ERP", "role": "lead"},
        {"id": 4, "name": "Payroll", "role": "member"},
    ],
    "warnings": [],
}

me_organizations_list = extend_schema(
    operation_id="me_organizations_list",
    summary="List your organizations",
    description=(
        "Every organization you are a member of, by name, with your role in each: "
        "`[]` for none. Not paginated. Use a `slug` from here in `/t/<slug>/` URLs; "
        "`organization_id` is the organization's public id, which never changes."
    ),
    tags=["organizations"],
    parameters=openapi.TOKEN_PARAMETERS,
    responses={200: MembershipSerializer(many=True), **openapi.TOKEN_ERRORS},
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            # A list answer: drf-spectacular puts the example in a list itself.
            value={
                "organization_id": ACME_ID,
                "slug": "acme",
                "name": "Acme",
                "role": "owner",
            },
        ),
    ],
)

organization_retrieve = extend_schema(
    operation_id="organization_retrieve",
    summary="Get the organization",
    description=(
        "The organization as you see it: its id, slug and name, your role, when it "
        "was created, and the teams you are in with your role in each. A script "
        "that keeps a slug can compare `organization_id` with the one it stored "
        "before acting: a slug may be given to another organization once its "
        "organization is gone. With an API key: the key's role here, null for a "
        "team key, and `teams` its one team with its role there, or `[]`. "
        "`warnings` says what needs an owner or admin: `no_active_destination` "
        "while the organization's alerts reach nobody."
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    responses={200: OrganizationSerializer, **TENANT_ERRORS},
    examples=[
        OpenApiExample("Acme", response_only=True, value=ACME),
        OpenApiExample(
            "No active destination",
            response_only=True,
            value={**ACME, "warnings": [NO_ACTIVE_DESTINATION]},
        ),
    ],
)


ACME_DELETED = {
    "organization_id": ACME_ID,
    "slug": "acme",
    "name": "Acme",
    "deleted_at": "2026-12-17T09:00:00Z",
    "purge_after": "2027-01-16T09:00:00Z",
}

organization_destroy = extend_schema(
    operation_id="organization_destroy",
    summary="Delete the organization",
    description=(
        "From this answer on, every URL under `/t/<slug>/` answers 404 to everyone, "
        "as an unknown slug does, and nothing of it runs: no check, no alert, no "
        "delivery, including those already queued. Everything in it is kept as it "
        "is: members, teams, monitors and their history, destinations, deliveries "
        "and API keys. Until `purge_after` (the server's grace period, 30 days "
        "unless it is set otherwise, fixed at the deletion) you can restore it with "
        "`POST /me/organizations/<slug>/restore`; after that nobody can. The slug stays taken. No body is read.\n\n"
        "For the owner only, with the password typed in the last 5 minutes. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    request=None,
    responses={
        202: DeletedOrganizationSerializer,
        403: openapi.key_refused(
            "`role_not_allowed`: only the owner deletes the organization; "
            "confirming the password would not help. `reauth_required`: "
            + openapi.REAUTH_REQUIRED_TEXT,
            role_not_allowed=openapi.ROLE_NOT_ALLOWED,
            reauth_required=openapi.REAUTH_REQUIRED,
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Deleted", response_only=True, status_codes=[202], value=ACME_DELETED
        )
    ],
)

me_organizations_restore = extend_schema(
    operation_id="me_organizations_restore",
    summary="Restore a deleted organization",
    description=(
        "Brings back an organization you deleted, as it was: its members, teams, "
        "monitors and their history, destinations and API keys. Checks resume within "
        "seconds. Deliveries still waiting when it is restored are not "
        "sent: they end `skipped` with the reason `organization_was_deleted`, and "
        "stay in the delivery log. Incidents open at the deletion stay open until "
        "checks resolve them. No body is read.\n\n"
        "For its owner only, before its `purge_after`, with the password typed in "
        "the last 5 minutes. A slug that does not exist, an organization that is "
        "not deleted, one whose `purge_after` has passed, and one you are not the "
        "owner of all answer the same 404."
    ),
    tags=["organizations"],
    parameters=[SLUG, *openapi.TOKEN_PARAMETERS],
    request=None,
    responses={
        200: MembershipSerializer,
        403: openapi.coded_error(
            "`reauth_required`: "
            + openapi.REAUTH_REQUIRED_TEXT
            + openapi.FACTOR_REFUSED_TEXT,
            reauth_required=openapi.REAUTH_REQUIRED,
            mfa_required=openapi.MFA_REQUIRED,
            mfa_enrollment_required=openapi.MFA_ENROLLMENT_REQUIRED,
        ),
        404: openapi.error(
            "No such deleted organization that you own and may still restore: "
            "every case answers the same.",
            not_found="Not found.",
        ),
        **openapi.TOKEN_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Restored",
            response_only=True,
            status_codes=[200],
            value={
                "organization_id": ACME_ID,
                "slug": "acme",
                "name": "Acme",
                "role": "owner",
            },
        )
    ],
)

# The organization's people: no API key acts on them.
ROLE_NOT_ALLOWED = openapi.key_refused(
    "`role_not_allowed`: your role here does not allow this."
)
# An action that checks a role, then asks for the password.
ROLE_OR_REAUTH = openapi.key_refused(
    "`role_not_allowed`: your role here does not allow this; confirming the "
    "password would not help. `reauth_required`: " + openapi.REAUTH_REQUIRED_TEXT,
    role_not_allowed=openapi.ROLE_NOT_ALLOWED,
    reauth_required=openapi.REAUTH_REQUIRED,
)
LEAVE_REFUSED = openapi.key_refused(
    "`mfa_required`, `mfa_enrollment_required`: an owner or admin, from a session "
    "that has not proven their second factor. `reauth_required`: you are the only "
    "person here, and " + openapi.REAUTH_REQUIRED_TEXT,
    mfa_required=openapi.MFA_REQUIRED,
    mfa_enrollment_required=openapi.MFA_ENROLLMENT_REQUIRED,
    reauth_required=openapi.REAUTH_REQUIRED,
)
ALREADY_A_MEMBER = "Already an active member of this organization."
PEOPLE_NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps these people's emails.", 200
)

INVITE_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The invite's `id`, from `GET /t/<slug>/invites/`.",
    examples=[OpenApiExample("7", value=7)],
)

NEW_DEV_INVITE = {
    "id": 7,
    "email": "new.dev@acme.example",
    "role": "member",
    "created_at": "2026-12-03T09:00:00Z",
    "expires_at": "2026-12-10T09:00:00Z",
    "mail_status": "not_sent",
}

invites_list = extend_schema(
    operation_id="invites_list",
    summary="List the pending invites",
    description=(
        "The invites of this organization that still work: not used, revoked or "
        "expired. Newest first. Never their tokens: those were shown once, to "
        "whoever made each invite. For the owner and admins. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[
        PEOPLE_NO_STORE,
        *TENANT_PARAMETERS,
        openapi.limit_parameter("Invites"),
        openapi.offset_parameter("newest first"),
    ],
    responses={200: InvitePageSerializer, 403: ROLE_NOT_ALLOWED, **TENANT_ERRORS},
    examples=[
        OpenApiExample(
            "One, made by the owner",
            response_only=True,
            value={
                "count": 1,
                "next": None,
                "previous": None,
                "results": [{**NEW_DEV_INVITE, "created_by": "owner@acme.example"}],
            },
        ),
    ],
)

invites_create = extend_schema(
    operation_id="invites_create",
    summary="Invite someone",
    description=(
        "Makes a one-time invite for this email and role. When Pulse sends mail, the "
        "invitee gets its token by mail at this address, and the answer's `token` is "
        "null: `mail_status` says where the mail is (`GET /t/<slug>/invites/` later). "
        "When Pulse sends no mail, the answer holds the `token`, this once, and "
        "`mail_status` is `not_sent`: hand it to the invitee yourself. Pulse keeps "
        "only a hash. Someone new signs up with it (`POST /signup` with "
        "`invite_token`); someone with an account accepts it (`POST "
        "/invites/accept`). It works once, for 7 days, and only for an account with "
        "this email.\n\n"
        "The answer is the same whether or not the email has an account. Inviting a "
        "`member`: the owner and admins. Inviting an `admin`: the owner only, with "
        "the password typed in the last 5 minutes. An email that is an active "
        "member here already: `409`. Several invites for one email may be pending; "
        "the first one used joins, the others then answer `409`. A new member is in "
        "no team: a lead or an admin adds them to one. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[
        openapi.response_header(
            "Cache-Control", "`no-store`: no cache keeps the token.", 201
        ),
        *TENANT_PARAMETERS,
    ],
    request=InviteCreateSerializer,
    responses={
        201: NewInviteSerializer,
        400: openapi.field_errors(
            "The email or the role is missing or refused; `owner` among them: "
            "ownership moves only by a transfer.",
            bad_email={"email": ["Enter a valid email address."]},
            owner={"role": ['"owner" is not a valid choice.']},
        ),
        403: ROLE_OR_REAUTH,
        409: openapi.error(
            "The email is an active member of this organization already.",
            member=ALREADY_A_MEMBER,
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "A new developer, as a member",
            request_only=True,
            value={"email": "new.dev@acme.example", "role": "member"},
        ),
        OpenApiExample(
            "Pulse sends mail",
            response_only=True,
            status_codes=[201],
            value={**NEW_DEV_INVITE, "token": None, "mail_status": "queued"},
        ),
        OpenApiExample(
            "Pulse sends no mail",
            response_only=True,
            status_codes=[201],
            value={**NEW_DEV_INVITE, "token": "k9Vb..."},
        ),
    ],
)

invites_destroy = extend_schema(
    operation_id="invites_destroy",
    summary="Revoke an invite",
    description=(
        "The invite stops working at once. An invite to be a member: the owner and "
        "admins. An invite to be an admin: the owner only. An invite that is used, "
        "revoked, expired, unknown or of another organization: `404`. No body. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[*TENANT_PARAMETERS, INVITE_ID],
    request=None,
    responses={
        204: OpenApiResponse(description="Revoked. No body."),
        403: ROLE_NOT_ALLOWED,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no invite of this organization with this id is pending: "
            "used, revoked, expired and unknown answer the same.",
            no_organization="Not found.",
            no_invite="Invite 7 not found.",
        ),
    },
)

invites_resend = extend_schema(
    operation_id="invites_resend",
    summary="Mail an invite again",
    description=(
        "Only when Pulse sends mail. The invite gets a new token, mailed to its "
        "address; the one mailed before stops working at once. It works for 7 days "
        "from now. An invite to be a member: the owner and admins. An invite to be "
        "an admin: the owner only, with a recent password. At most 3 times an invite "
        "in a clock hour. No body. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[*TENANT_PARAMETERS, INVITE_ID, PEOPLE_NO_STORE],
    request=None,
    responses={
        200: InviteSerializer,
        403: ROLE_OR_REAUTH,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no invite of this organization with this id is pending: "
            "used, revoked, expired and unknown answer the same.",
            no_organization="Not found.",
            no_invite="Invite 7 not found.",
        ),
        409: openapi.error(
            "Pulse sends no mail: there is nothing to resend.",
            mail_off="Pulse sends no mail: revoke this invite and make a new one to "
            "hand over its token.",
        ),
        429: openapi.tenant_throttled(
            "Or this invite was resent 3 times this clock hour: `limit` is "
            "`invite_resends_per_hour`.",
            invite_resent_too_often={
                "detail": openapi.THROTTLED_TEXT,
                "limit": "invite_resends_per_hour",
            },
        ),
        503: openapi.error(
            "The resends cannot be counted right now. Try again after `Retry-After` "
            "seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
        ),
    },
    examples=[
        OpenApiExample(
            "Mailed again",
            response_only=True,
            status_codes=[200],
            value={
                **NEW_DEV_INVITE,
                "expires_at": "2026-12-12T09:00:00Z",
                "created_by": "owner@acme.example",
                "mail_status": "queued",
            },
        ),
    ],
)

invites_accept = extend_schema(
    operation_id="invites_accept",
    summary="Accept an invite",
    description=(
        "You join the invite's organization with its role, in no team; your other "
        "organizations are untouched. Log in first: your account's email must be "
        "the invite's. Someone without an account signs up with the token instead "
        "(`POST /signup` with `invite_token`).\n\n"
        "A token that is unknown, used, revoked or expired, or for another email, "
        "answers the same `400`: it never says which. An active member of that "
        "organization already: `409`, and the invite is not used."
    ),
    tags=["organizations"],
    request=InviteTokenSerializer,
    parameters=openapi.TOKEN_PARAMETERS,
    responses={
        201: MembershipSerializer,
        400: openapi.field_errors(
            "The token does not work, whatever the reason; or it is missing.",
            not_valid={"token": ["This invite is not valid."]},
        ),
        409: openapi.error(
            "You are an active member of that organization already. The invite is "
            "not used.",
            member=ALREADY_A_MEMBER,
        ),
        **openapi.TOKEN_ERRORS,
    },
    examples=[
        OpenApiExample("A token", request_only=True, value={"token": "k9Vb..."}),
        OpenApiExample(
            "Joined Acme",
            response_only=True,
            status_codes=[201],
            value={
                "organization_id": ACME_ID,
                "slug": "acme",
                "name": "Acme",
                "role": "member",
            },
        ),
    ],
)

MEMBER_ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The member's `id` (their membership), from `GET /t/<slug>/members/`.",
    examples=[OpenApiExample("4", value=4)],
)

OWNER = {
    "id": 1,
    "email": "owner@acme.example",
    "role": "owner",
    "joined_at": "2026-11-25T09:00:00Z",
    "invited_by": None,
}
NEW_DEV = {
    "id": 4,
    "email": "new.dev@acme.example",
    "role": "member",
    "joined_at": "2026-12-03T10:00:00Z",
    "invited_by": "owner@acme.example",
}

members_list = extend_schema(
    operation_id="members_list",
    summary="List the members",
    description=(
        "Everyone in this organization, with their role, when they joined and who "
        "invited them. By id. For the owner and admins; every member reads the "
        "people of each team in `GET /t/<slug>/teams/<id>/`. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[
        PEOPLE_NO_STORE,
        *TENANT_PARAMETERS,
        openapi.limit_parameter("Members"),
        openapi.offset_parameter("by id"),
    ],
    responses={
        200: OrganizationMemberPageSerializer,
        403: ROLE_NOT_ALLOWED,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "The owner and a new developer",
            response_only=True,
            value={
                "count": 2,
                "next": None,
                "previous": None,
                "results": [OWNER, NEW_DEV],
            },
        ),
    ],
)

members_partial_update = extend_schema(
    operation_id="members_partial_update",
    summary="Promote or demote a member",
    description=(
        "`admin` makes a member an admin; `member` makes an admin a member. The role "
        "they have already: `200`, nothing changes. The owner's role changes only by "
        "a transfer of ownership: `owner`, or the owner's own entry, is a `400`. "
        "Their teams and their roles in them do not change.\n\n"
        "A demoted admin has a member's access from their next request, and the "
        "invites they made that are still pending are revoked. For the owner only, "
        "with the password typed in the last 5 minutes. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[*TENANT_PARAMETERS, MEMBER_ID],
    request=RoleChangeSerializer,
    responses={
        200: OrganizationMemberSerializer,
        400: openapi.field_errors(
            "The role is missing or refused, or this is the owner.",
            owner={"role": ['"owner" is not a valid choice.']},
            the_owner={
                "role": ["Only a transfer of ownership makes or unmakes an owner."]
            },
        ),
        403: ROLE_OR_REAUTH,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no active member of this organization has this id.",
            no_organization="Not found.",
            no_member="Member 4 not found.",
        ),
    },
    examples=[
        OpenApiExample("Made an admin", request_only=True, value={"role": "admin"}),
        OpenApiExample(
            "Made an admin",
            response_only=True,
            status_codes=[200],
            value={**NEW_DEV, "role": "admin"},
        ),
    ],
)


members_destroy = extend_schema(
    operation_id="members_destroy",
    summary="Remove a member",
    description=(
        "Their access ends at once: their next request here answers `404`, as an "
        "unknown slug does. With it, their places in teams end, the pending invites they "
        "made and those made to their email are revoked, and the monitors they are the "
        "contact of have none; those monitors stay in their teams and are still "
        "checked. Their other organizations and the API keys they created do not "
        "change, nor does a pending invite to another address of theirs. Invited "
        "again, they come back with a new membership `id`, in no team.\n\n"
        "A member: the owner and admins. An admin: the owner only. With the password "
        "typed in the last 5 minutes. No body. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=[*TENANT_PARAMETERS, MEMBER_ID],
    request=None,
    responses={
        204: OpenApiResponse(description="Removed. No body."),
        400: openapi.field_errors(
            "This is your own membership.",
            oneself={"non_field_errors": ["Leave with POST /t/<slug>/leave."]},
        ),
        403: ROLE_OR_REAUTH,
        **openapi.TENANT_TOKEN_ERRORS,
        404: openapi.error(
            f"{SAME_404} Or no active member of this organization has this id.",
            no_organization="Not found.",
            no_member="Member 4 not found.",
        ),
        409: openapi.error(
            "This is the owner's membership.", owner="Transfer ownership first."
        ),
    },
)

organization_leave = extend_schema(
    operation_id="organization_leave",
    summary="Leave the organization",
    description=(
        "Your access here ends at once, with your places in teams, the pending "
        "invites you made or were sent, and your name as the contact of monitors, as when you are removed "
        "(`DELETE /t/<slug>/members/<id>/`). Your other organizations do not change.\n\n"
        "The owner transfers ownership first (`POST /t/<slug>/ownership/`). An owner "
        "who is the only active member deletes the organization by leaving, as "
        "`DELETE /t/<slug>/` does: that needs the password typed in the last 5 "
        "minutes, and they can restore it until its `purge_after`. Nobody else is "
        "asked for a recent password. No body. "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    request=None,
    responses={
        204: OpenApiResponse(description="Left. No body."),
        403: LEAVE_REFUSED,
        **TENANT_ERRORS,
        409: openapi.error(
            "You are the owner, and someone else is an active member.",
            owner="Transfer ownership first.",
        ),
    },
)


ownership_create = extend_schema(
    operation_id="ownership_create",
    summary="Transfer ownership",
    description=(
        "Hands the organization to another active admin, who becomes its owner; "
        "you become an admin, from your next request. There is always exactly one "
        "owner. You keep your teams, your roles in them and the monitors you are "
        "the contact of. The invites to be an admin that you made and that are "
        "still pending are revoked with it; your invites to be a member still "
        "work.\n\n"
        "For the owner only, with the password typed in the last 5 minutes. To hand "
        "it to a member, make them an admin first (`PATCH "
        "/t/<slug>/members/<id>/`). "
        f"{openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["organizations"],
    parameters=TENANT_PARAMETERS,
    request=OwnershipTransferSerializer,
    responses={
        200: OrganizationMemberSerializer,
        400: openapi.field_errors(
            "`membership_id` is missing or not a number, or it is not another "
            "active admin of this organization: a member, yourself, someone whose "
            "account is gone, or no member here answer the same.",
            missing={"membership_id": ["This field is required."]},
            not_an_admin={
                "membership_id": [
                    "Ownership goes only to another active admin of this organization."
                ]
            },
        ),
        403: ROLE_OR_REAUTH,
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample("To an admin", request_only=True, value={"membership_id": 4}),
        OpenApiExample(
            "The new owner",
            response_only=True,
            status_codes=[200],
            value={**NEW_DEV, "role": "owner"},
        ),
    ],
)
