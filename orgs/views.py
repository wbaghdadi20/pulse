"""HTTP layer only, as in monitors/views.py."""

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import current_user

from . import openapi, services
from .permissions import current_membership
from .serializers import MembershipSerializer, OrganizationSerializer


class MyOrganizationsView(APIView):
    """/me/organizations : every organization the caller is an active member of."""

    @openapi.me_organizations_list
    def get(self, request: Request) -> Response:
        memberships = services.memberships_of(current_user(request))
        return Response(MembershipSerializer(memberships, many=True).data)


class OrganizationView(APIView):
    """/t/<slug>/ : the organization, as the calling member sees it."""

    @openapi.organization_retrieve
    def get(self, request: Request) -> Response:
        return Response(OrganizationSerializer(current_membership(request)).data)
