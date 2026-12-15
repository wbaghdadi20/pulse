"""HTTP layer only, as in monitors/views.py. Like the organization's people, keys are
the owner's and the admins': the role's 403 comes before the body and the key's 404."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from core.pagination import DefaultPagination
from orgs.permissions import current_factor, current_membership
from orgs.policy import Action
from orgs.views import ActionsByMethod

from . import openapi, services
from .serializers import (
    ApiKeyCreateSerializer,
    ApiKeyQuerySerializer,
    ApiKeySerializer,
    NewApiKeySerializer,
)

NO_STORE = {"Cache-Control": "no-store"}


class ApiKeyListView(ActionsByMethod):
    """/t/<slug>/api-keys/ : the organization's keys, and making one."""

    actions = {
        "GET": Action.MANAGE_API_KEYS,
        "HEAD": Action.MANAGE_API_KEYS,
        "POST": Action.MANAGE_API_KEYS,
    }

    @openapi.api_keys_list
    def get(self, request: Request) -> Response:
        query = ApiKeyQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        paginator = DefaultPagination()
        found = services.list_keys(query.validated_data["revoked"])
        page = paginator.paginate_queryset(found, request, view=self)
        response = paginator.get_paginated_response(
            ApiKeySerializer(page, many=True, context={"request": request}).data
        )
        response["Cache-Control"] = "no-store"
        return response

    @openapi.api_keys_create
    def post(self, request: Request) -> Response:
        serializer = ApiKeyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        made = services.create_key(
            current_membership(request),
            serializer.validated_data,
            factor=current_factor(request),
        )
        return Response(
            NewApiKeySerializer(
                made.key, context={"secret": made.secret, "request": request}
            ).data,
            status=status.HTTP_201_CREATED,
            headers=NO_STORE,
        )


class ApiKeyDetailView(ActionsByMethod):
    """/t/<slug>/api-keys/<pk>/ : revoking a key."""

    actions = {"DELETE": Action.MANAGE_API_KEYS}

    @openapi.api_keys_destroy
    def delete(self, request: Request, pk: int) -> Response:
        services.revoke_key(
            current_membership(request), pk, factor=current_factor(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
