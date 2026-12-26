"""The organization's alert routes are the owner's and the admins': the role's 403
comes before any lookup or body, as on destinations."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from core.pagination import AfterIdPagination
from orgs.permissions import current_actor
from orgs.policy import Action
from orgs.views import ActionsByMethod

from . import route_openapi, routes
from .route_serializers import RouteSerializer, RouteWriteSerializer

MANAGE = Action.MANAGE_ROUTES


class RouteListView(ActionsByMethod):
    """/t/<slug>/routes/ : the organization's routes."""

    actions = {"GET": MANAGE, "HEAD": MANAGE, "POST": MANAGE}

    @route_openapi.routes_list
    def get(self, request: Request) -> Response:
        paginator = AfterIdPagination()
        page = paginator.paginate_queryset(routes.list_routes(), request, view=self)
        return paginator.get_paginated_response(RouteSerializer(page, many=True).data)

    @route_openapi.routes_create
    def post(self, request: Request) -> Response:
        serializer = RouteWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        made = routes.create_route(current_actor(request), serializer.validated_data)
        return Response(
            RouteSerializer(routes.route_by_id(made.pk)).data,
            status=status.HTTP_201_CREATED,
        )


class RouteDetailView(ActionsByMethod):
    """/t/<slug>/routes/<pk>/ : one route."""

    actions = {"GET": MANAGE, "HEAD": MANAGE, "PATCH": MANAGE, "DELETE": MANAGE}

    @route_openapi.routes_retrieve
    def get(self, request: Request, pk: int) -> Response:
        return Response(RouteSerializer(routes.route_by_id(pk)).data)

    @route_openapi.routes_update
    def patch(self, request: Request, pk: int) -> Response:
        routes.route_by_id(pk)  # 404 before validating the body
        serializer = RouteWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        routes.change_route(current_actor(request), pk, serializer.validated_data)
        return Response(RouteSerializer(routes.route_by_id(pk)).data)

    @route_openapi.routes_destroy
    def delete(self, request: Request, pk: int) -> Response:
        routes.delete_route(current_actor(request), pk)
        return Response(status=status.HTTP_204_NO_CONTENT)
