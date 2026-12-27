from collections.abc import Callable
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


class ReportPagination(DefaultPagination):
    """For the reliability report's lists, whose items hold up to 90 stretches: at most
    40, so that the largest page stays under 2,000,000 bytes (docs/adr/0065)."""

    max_limit = 40

    def paginate_read[T](
        self, read: Callable[[int, int], tuple[int, list[T]]], request: Request
    ) -> list[T]:
        """The page of a list that is not a queryset: `read(limit, offset)` gives the
        count of all of it and the page's rows."""
        self.request = request
        limit = self.get_limit(request)
        assert limit is not None, "default_limit is always set"
        self.limit, self.offset = limit, self.get_offset(request)
        self.count, rows = read(self.limit, self.offset)
        return rows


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
        rows = self._rows(page, limit + 1)
        self.next_key = rows[limit - 1].pk if len(rows) > limit else None
        return rows[:limit]

    def get_paginated_response(self, data: Any) -> Response:
        return Response({"next": self._next_link(), "results": data})

    def _page[M: Model](self, queryset: QuerySet[M], request: Request) -> QuerySet[M]:
        raise NotImplementedError

    def _rows[M: Model](self, page: QuerySet[M], count: int) -> list[M]:
        return list(page[:count])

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
        if "before" not in request.query_params:
            return queryset.order_by("-pk")
        try:
            before = int(request.query_params["before"])
        except ValueError:
            before = 0
        if before < 1:
            raise ValidationError(
                {"before": ["Must be the id of the last row seen, from `next`."]}
            )
        return queryset.filter(pk__lt=before).order_by("-pk")


class IdsFirstPagination(BeforeIdPagination):
    """BeforeIdPagination for the rows of one owner, with an index on (owner, id): a
    subquery finds the page's ids in that index alone. In one step Postgres may walk the
    primary key instead, past every newer row of the other owners (docs/adr/0011)."""

    def _rows[M: Model](self, page: QuerySet[M], count: int) -> list[M]:
        return list(page.filter(pk__in=page.values("pk")[:count]))
