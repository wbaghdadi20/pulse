"""HTTP layer only, as in monitors/views.py."""

from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import DefaultPagination

from . import openapi, services
from .serializers import TeamDetailSerializer, TeamSerializer


class TeamListView(APIView):
    """/teams/ : every team of the organization."""

    @openapi.teams_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        page = paginator.paginate_queryset(services.list_teams(), request, view=self)
        return paginator.get_paginated_response(TeamSerializer(page, many=True).data)


class TeamDetailView(APIView):
    """/teams/<pk>/ : one team, and who is in it."""

    @openapi.teams_retrieve
    def get(self, request: Request, pk: int) -> Response:
        return Response(TeamDetailSerializer(services.get_team(pk)).data)
