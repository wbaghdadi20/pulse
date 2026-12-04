"""HTTP layer only, as in monitors/views.py."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import DefaultPagination
from orgs.permissions import current_actor, current_membership

from . import openapi, services
from .serializers import TeamDetailSerializer, TeamSerializer, TeamWriteSerializer


class TeamListView(APIView):
    """/teams/ : every team of the organization, and making one."""

    @openapi.teams_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        page = paginator.paginate_queryset(services.list_teams(), request, view=self)
        return paginator.get_paginated_response(TeamSerializer(page, many=True).data)

    @openapi.teams_create
    def post(self, request: Request) -> Response:
        serializer = TeamWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)  # 400 before the role's 403
        team = services.create_team(
            current_actor(request), serializer.validated_data["name"]
        )
        return Response(
            TeamDetailSerializer(services.get_team(team.pk)).data,
            status=status.HTTP_201_CREATED,
        )


class TeamDetailView(APIView):
    """/teams/<pk>/ : one team, and who is in it."""

    @openapi.teams_retrieve
    def get(self, request: Request, pk: int) -> Response:
        return Response(TeamDetailSerializer(services.get_team(pk)).data)

    @openapi.teams_partial_update
    def patch(self, request: Request, pk: int) -> Response:
        team = services.team_by_id(pk)  # 404 before validating the body
        serializer = TeamWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        services.change_team(current_actor(request), team, serializer.validated_data)
        return Response(TeamDetailSerializer(services.get_team(pk)).data)

    @openapi.teams_destroy
    def delete(self, request: Request, pk: int) -> Response:
        services.delete_team(current_membership(request), pk)
        return Response(status=status.HTTP_204_NO_CONTENT)
