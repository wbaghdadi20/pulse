"""HTTP layer only, as in monitors/views.py."""

from typing import Any, ClassVar

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import services as accounts
from accounts.authentication import current_access, current_user
from accounts.permissions import sensitive
from core.pagination import DefaultPagination
from teams import services as team_services

from . import (
    departures,
    invites,
    members,
    openapi,
    organization_warnings,
    services,
)
from .permissions import (
    Allows,
    RoleAllows,
    current_factor,
    current_key,
    current_membership,
)
from .policy import Action
from .serializers import (
    AsSeen,
    DeletedOrganizationSerializer,
    InviteCreateSerializer,
    InviteSerializer,
    InviteTokenSerializer,
    MembershipSerializer,
    NewInviteSerializer,
    OrganizationMemberSerializer,
    OrganizationSerializer,
    OwnershipTransferSerializer,
    RoleChangeSerializer,
)


class MyOrganizationsView(APIView):
    """/me/organizations : every organization the caller is an active member of."""

    @openapi.me_organizations_list
    def get(self, request: Request) -> Response:
        memberships = members.memberships_of(current_user(request))
        return Response(MembershipSerializer(memberships, many=True).data)


class RestoreOrganizationView(APIView):
    """/me/organizations/<slug>/restore : its owner brings a deleted organization
    back, within its grace period."""

    @openapi.me_organizations_restore
    def post(self, request: Request, slug: str) -> Response:
        membership = services.restore_organization(
            current_user(request),
            slug,
            factor=current_factor(request),
            recent_password=accounts.password_is_recent(current_access(request)),
        )
        return Response(MembershipSerializer(membership).data)


class AcceptInviteView(APIView):
    """/invites/accept : an existing account joins an invite's organization."""

    @openapi.invites_accept
    def post(self, request: Request) -> Response:
        serializer = InviteTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        membership = invites.accept_invite(
            current_user(request), serializer.validated_data["token"]
        )
        return Response(
            MembershipSerializer(membership).data, status=status.HTTP_201_CREATED
        )


class OrganizationView(APIView):
    """/t/<slug>/ : the organization, as the calling member or key sees it; its
    owner deletes it."""

    def get_permissions(self) -> list[Any]:
        if self.request.method == "DELETE":
            return [
                permission()
                for permission in sensitive(Allows(Action.DELETE_ORGANIZATION))
            ]
        return list(super().get_permissions())

    @openapi.organization_retrieve
    def get(self, request: Request) -> Response:
        key = current_key(request)
        warnings = organization_warnings.of_this_organization()
        if key is not None:
            seen = AsSeen.by_key(key.organization, key.key, warnings)
        else:
            membership = current_membership(request)
            seen = AsSeen.by_member(
                membership, team_services.teams_of(membership), warnings
            )
        return Response(OrganizationSerializer(seen).data)

    @openapi.organization_destroy
    def delete(self, request: Request) -> Response:
        org = services.delete_organization(
            current_membership(request), factor=current_factor(request)
        )
        return Response(
            DeletedOrganizationSerializer(org).data, status=status.HTTP_202_ACCEPTED
        )


class ActionsByMethod(APIView):
    """The organization action each method needs, checked after the defaults. For a
    method in `narrowed`, the role alone: its service narrows the action from the
    body or the object and requires that one with the second factor."""

    actions: ClassVar[dict[str, Action]] = {}
    narrowed: ClassVar[frozenset[str]] = frozenset()

    def get_permissions(self) -> list[Any]:
        permissions = list(super().get_permissions())
        action = self.actions.get(self.request.method or "")
        if action is not None:
            allows = RoleAllows if self.request.method in self.narrowed else Allows
            permissions.append(allows(action)())
        return permissions


class InviteListView(ActionsByMethod):
    """/t/<slug>/invites/ : the pending invites, and making one. Inviting an admin
    needs more, once the body says so: the service checks it."""

    actions = {
        "GET": Action.SEE_MEMBERS,
        "HEAD": Action.SEE_MEMBERS,
        "POST": Action.INVITE_MEMBER,
    }
    narrowed = frozenset({"POST"})

    @openapi.invites_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        pending = invites.pending_invites(current_membership(request).organization)
        page = paginator.paginate_queryset(pending, request, view=self)
        response = paginator.get_paginated_response(
            InviteSerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response

    @openapi.invites_create
    def post(self, request: Request) -> Response:
        serializer = InviteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        made = invites.create_invite(
            current_membership(request),
            serializer.validated_data["email"],
            serializer.validated_data["role"],
            recent_password=accounts.password_is_recent(current_access(request)),
            factor=current_factor(request),
        )
        return Response(
            NewInviteSerializer(made).data,
            status=status.HTTP_201_CREATED,
            headers={"Cache-Control": "no-store"},
        )


class InviteDetailView(ActionsByMethod):
    """/t/<slug>/invites/<pk>/ : revoking a pending invite. An admin's invite is the
    owner's to revoke: the service checks that."""

    actions = {"DELETE": Action.INVITE_MEMBER}
    narrowed = frozenset({"DELETE"})

    @openapi.invites_destroy
    def delete(self, request: Request, pk: int) -> Response:
        invites.revoke_invite(
            current_membership(request), pk, factor=current_factor(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class InviteResendView(ActionsByMethod):
    """/t/<slug>/invites/<pk>/resend/ : mailing a pending invite again, with a new
    token. An admin's invite is the owner's to resend: the service checks that."""

    actions = {"POST": Action.INVITE_MEMBER}
    narrowed = frozenset({"POST"})

    @openapi.invites_resend
    def post(self, request: Request, pk: int) -> Response:
        invite = invites.resend_invite(
            current_membership(request),
            pk,
            recent_password=accounts.password_is_recent(current_access(request)),
            factor=current_factor(request),
        )
        return Response(
            InviteSerializer(invite).data, headers={"Cache-Control": "no-store"}
        )


class MemberListView(ActionsByMethod):
    """/t/<slug>/members/ : the organization's members."""

    actions = {"GET": Action.SEE_MEMBERS, "HEAD": Action.SEE_MEMBERS}

    @openapi.members_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        people = members.members_of(current_membership(request).organization)
        page = paginator.paginate_queryset(people, request, view=self)
        response = paginator.get_paginated_response(
            OrganizationMemberSerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response


class MemberDetailView(APIView):
    """/t/<slug>/members/<pk>/ : promoting a member or demoting an admin, and
    removing one. An admin's removal is the owner's: the service checks that, then
    the second factor and the password."""

    def get_permissions(self) -> list[Any]:
        if self.request.method == "PATCH":
            return [permission() for permission in sensitive(Allows(Action.SET_ADMIN))]
        permissions = list(super().get_permissions())
        if self.request.method == "DELETE":
            permissions.append(RoleAllows(Action.REMOVE_MEMBER)())
        return permissions

    @openapi.members_partial_update
    def patch(self, request: Request, pk: int) -> Response:
        serializer = RoleChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = members.change_role(
            current_membership(request),
            pk,
            serializer.validated_data["role"],
            factor=current_factor(request),
        )
        return Response(OrganizationMemberSerializer(member).data)

    @openapi.members_destroy
    def delete(self, request: Request, pk: int) -> Response:
        departures.remove_member(
            current_membership(request),
            pk,
            recent_password=accounts.password_is_recent(current_access(request)),
            factor=current_factor(request),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class LeaveView(APIView):
    """/t/<slug>/leave : the caller leaves the organization; its owner, once alone,
    deletes it by leaving."""

    @openapi.organization_leave
    def post(self, request: Request) -> Response:
        departures.leave(
            current_membership(request),
            recent_password=accounts.password_is_recent(current_access(request)),
            factor=current_factor(request),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class OwnershipView(APIView):
    """/t/<slug>/ownership/ : the owner hands the organization to an admin."""

    def get_permissions(self) -> list[Any]:
        if self.request.method == "POST":
            return [
                permission()
                for permission in sensitive(Allows(Action.TRANSFER_OWNERSHIP))
            ]
        return list(super().get_permissions())

    @openapi.ownership_create
    def post(self, request: Request) -> Response:
        serializer = OwnershipTransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        owner = members.transfer_ownership(
            current_membership(request),
            serializer.validated_data["membership_id"],
            factor=current_factor(request),
        )
        return Response(OrganizationMemberSerializer(owner).data)
