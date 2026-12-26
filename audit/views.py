"""The audit log is read only, and every answer is no-store: it holds emails."""

from rest_framework.request import Request
from rest_framework.response import Response

from orgs.permissions import current_factor, current_membership
from orgs.policy import Action
from orgs.views import ActionsByMethod

from . import openapi, reading
from .pagination import NewestEntriesPagination
from .serializers import AuditEventSerializer, AuditFilterSerializer


class AuditListView(ActionsByMethod):
    """/t/<slug>/audit/ : the entries the caller may see, newest first."""

    actions = {"GET": Action.READ_OWN_ENTRIES, "HEAD": Action.READ_OWN_ENTRIES}

    @openapi.audit_list
    def get(self, request: Request) -> Response:
        # From a QueryDict, DRF reads an empty value as none.
        query = AuditFilterSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        entries = reading.list_entries(
            current_membership(request), current_factor(request), query.validated_data
        )
        paginator = NewestEntriesPagination()
        page = paginator.paginate_queryset(entries, request, view=self)
        response = paginator.get_paginated_response(
            AuditEventSerializer(reading.with_changes(page), many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response
