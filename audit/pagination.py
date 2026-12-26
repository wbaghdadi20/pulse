from django.db.models import Model, Q, QuerySet
from rest_framework.request import Request

from core.pagination import BeforeIdPagination


class NewestEntriesPagination(BeforeIdPagination):
    """?before=<last id seen>, as every log, but in the order of `at`, which the
    indexes of the audit log end in: a time window is then read from its own end, not
    from the newest entry back. Ids and times disagree only for entries written at
    the same moment."""

    def _page[M: Model](self, queryset: QuerySet[M], request: Request) -> QuerySet[M]:
        rows = queryset.order_by("-at", "-pk")
        before = self.before(request)
        if before is None:
            return rows
        at = queryset.filter(pk=before).values_list("at", flat=True).first()
        if at is None:  # deleted meanwhile, or seen under other filters
            return rows.filter(pk__lt=before)
        return rows.filter(Q(at__lt=at) | Q(pk__lt=before), at__lte=at)
