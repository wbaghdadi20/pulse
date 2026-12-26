from typing import Any

from django.db.models import Model, QuerySet
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.views import APIView


class DefaultPagination(LimitOffsetPagination):
    """?limit=20&offset=0 -> {"count": total, "next": url, "previous": url, "results": [...]}"""

    default_limit = 20
    max_limit = 100


class _KeysetPagination:
    """Keyset pagination by id: the next page starts past the last row of this one.
    Why it exists next to limit/offset: docs/adr/0011-keyset-pagination.md

    Same two methods as a DRF pagination class, but not one: it needs a queryset of
    model instances to filter in SQL, which is narrower than DRF's contract."""

    parameter: str

    def paginate_queryset[M: Model](
        self, queryset: QuerySet[M], request: Request, view: APIView | None = None
    ) -> list[M]:
        self.request = request
        page = self._page(queryset, request)
        limit = DefaultPagination().get_limit(request)
        assert limit is not None, "DefaultPagination always has a default_limit"
        self.limit = limit
        # One row more than asked for: if it is there, there is a next page. No COUNT.
        rows = list(page[: limit + 1])
        self.next_key = rows[limit - 1].pk if len(rows) > limit else None
        return rows[:limit]

    def get_paginated_response(self, data: Any) -> Response:
        return Response({"next": self._next_link(), "results": data})

    def _page[M: Model](self, queryset: QuerySet[M], request: Request) -> QuerySet[M]:
        raise NotImplementedError

    def _next_link(self) -> str | None:
        if self.next_key is None:
            return None
        url = self.request.build_absolute_uri()
        return str(replace_query_param(url, self.parameter, self.next_key))


class AfterIdPagination(_KeysetPagination):
    """?after=<last id seen>&limit=20 -> {"next": url, "results": [...]}, oldest
    first; without `after`, the first page."""

    parameter = "after"

    def _page[M: Model](self, queryset: QuerySet[M], request: Request) -> QuerySet[M]:
        try:
            after = int(request.query_params.get("after", "0"))
        except ValueError:
            after = -1
        if after < 0:
            raise ValidationError(
                {"after": ["Must be the id of the last row seen, or 0 to start."]}
            )
        return queryset.filter(pk__gt=after).order_by("pk")


class BeforeIdPagination(_KeysetPagination):
    """?before=<last id seen>&limit=20 -> {"next": url, "results": [...]}, newest
    first; without `before`, the first page."""

    parameter = "before"

    def _page[M: Model](self, queryset: QuerySet[M], request: Request) -> QuerySet[M]:
        before = self.before(request)
        rows = queryset.order_by("-pk")
        return rows if before is None else rows.filter(pk__lt=before)

    def before(self, request: Request) -> int | None:
        if "before" not in request.query_params:
            return None
        try:
            before = int(request.query_params["before"])
        except ValueError:
            before = 0
        if before < 1:
            raise ValidationError(
                {"before": ["Must be the id of the last row seen, from `next`."]}
            )
        return before
