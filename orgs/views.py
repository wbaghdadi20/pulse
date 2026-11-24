"""HTTP layer only, as in monitors/views.py."""

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import current_user

from . import services
from .serializers import MembershipSerializer


class MyOrganizationsView(APIView):
    """/me/organizations : every organization the caller is an active member of."""

    def get(self, request: Request) -> Response:
        memberships = services.memberships_of(current_user(request))
        return Response(MembershipSerializer(memberships, many=True).data)
