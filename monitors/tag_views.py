"""The organization's tags, and the tags of a monitor. Every member reads them, so a 404 and a body's 400 come
before the role's 403, as on teams."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import AfterIdPagination
from orgs.permissions import current_actor

from . import services, tag_openapi, tags
from .tag_serializers import TagSerializer, TagWriteSerializer


class TagListView(APIView):
    """/t/<slug>/tags/ : the organization's tags."""

    @tag_openapi.tags_list
    def get(self, request: Request) -> Response:
        paginator = AfterIdPagination()
        page = paginator.paginate_queryset(tags.list_tags(), request, view=self)
        return paginator.get_paginated_response(TagSerializer(page, many=True).data)

    @tag_openapi.tags_create
    def post(self, request: Request) -> Response:
        serializer = TagWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tag = tags.create_tag(current_actor(request), serializer.validated_data["name"])
        return Response(TagSerializer(tag).data, status=status.HTTP_201_CREATED)


class TagDetailView(APIView):
    """/t/<slug>/tags/<pk>/ : one tag."""

    @tag_openapi.tags_update
    def patch(self, request: Request, pk: int) -> Response:
        tags.tag_by_id(pk)  # 404 before validating the body
        serializer = TagWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tags.rename_tag(current_actor(request), pk, serializer.validated_data["name"])
        return Response(TagSerializer(tags.tag_by_id(pk)).data)

    @tag_openapi.tags_destroy
    def delete(self, request: Request, pk: int) -> Response:
        tags.delete_tag(current_actor(request), pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MonitorTagView(APIView):
    """/t/<slug>/monitors/<pk>/tags/<tag_id>/ : a tag on a monitor. A body is ignored."""

    @tag_openapi.monitors_tags_update
    def put(self, request: Request, pk: int, tag_id: int) -> Response:
        actor = current_actor(request)
        tags.attach(actor, services.get_monitor(pk, actor), tag_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @tag_openapi.monitors_tags_destroy
    def delete(self, request: Request, pk: int, tag_id: int) -> Response:
        actor = current_actor(request)
        tags.detach(actor, services.get_monitor(pk, actor), tag_id)
        return Response(status=status.HTTP_204_NO_CONTENT)
