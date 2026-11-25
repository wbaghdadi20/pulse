"""HTTP layer only, as in monitors/views.py."""

from typing import Any

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import current_user

from . import members, openapi, services
from .permissions import Allows, current_membership
from .policy import Action
from .serializers import (
    MembershipSerializer,
    OrganizationChangeSerializer,
    OrganizationSerializer,
)


class MyOrganizationsView(APIView):
    """/me/organizations : every organization the caller is an active member of."""

    @openapi.me_organizations_list
    def get(self, request: Request) -> Response:
        memberships = members.memberships_of(current_user(request))
        return Response(MembershipSerializer(memberships, many=True).data)


class OrganizationView(APIView):
    """/t/<slug>/ : the organization, as the calling member sees it. Changing it is
    for the roles the table allows."""

    def get_permissions(self) -> list[Any]:
        permissions = list(super().get_permissions())
        if self.request.method == "PATCH":
            permissions.append(Allows(Action.CHANGE_STATUS_ORIGINS)())
        return permissions

    @openapi.organization_retrieve
    def get(self, request: Request) -> Response:
        return Response(OrganizationSerializer(current_membership(request)).data)

    @openapi.organization_partial_update
    def patch(self, request: Request) -> Response:
        membership = current_membership(request)
        change = OrganizationChangeSerializer(data=request.data, partial=True)
        change.is_valid(raise_exception=True)
        if "status_origins" in change.validated_data:
            services.change_status_origins(
                membership.organization, change.validated_data["status_origins"]
            )
        return Response(OrganizationSerializer(membership).data)
