"""What a page of a monitor's incidents reads: its own rows only, however many of other
monitors are newer (docs/adr/0011). On committed rows, vacuumed as autovacuum leaves
them: Postgres costs an index alone by what is vacuumed."""

from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from core.pagination import IdsFirstPagination
from monitors import services
from monitors.models import Incident, Monitor
from tests.conftest import create_monitor

# One after another, as incidents open: monitor by monitor would make the good plan
# look cheaper than it is.
FILL = """
INSERT INTO incidents (monitor_id, kind, opened_at, resolved_at, cause)
SELECT (%s::bigint[])[1 + n %% %s], 'availability', now(), now(),
       '3 failed checks in a row'
FROM generate_series(1, %s) AS n
"""


@pytest.fixture
def noisy(committed) -> Monitor:
    """A fifth of all incidents, none of the newest."""
    noisy = create_monitor(name="noisy", contact=None)
    others = [create_monitor(name=f"m{n}", contact=None).pk for n in range(100)]
    with connection.cursor() as cursor:
        for monitors, incidents in (([noisy.pk], 20_000), (others, 80_000)):
            cursor.execute(FILL, [monitors, len(monitors), incidents])
        cursor.execute("VACUUM ANALYZE incidents")
    return noisy


def test_a_page_reads_its_own_rows_however_many_are_newer(noisy):
    middle = Incident.objects.filter(monitor=noisy).order_by("pk")[5_000].pk

    read = {
        (only_open, before): most_rows_read(noisy, only_open, before)
        for only_open in (False, True)
        for before in ("", f"&before={middle}")
    }

    assert max(read.values()) <= 21, read


def most_rows_read(monitor: Monitor, only_open: bool, before: str) -> int:
    """The most rows a scan of the page's statement touched, those it dropped too."""
    request = Request(APIRequestFactory().get(f"/?limit=20{before}"))
    with CaptureQueriesContext(connection) as captured:
        IdsFirstPagination().paginate_queryset(
            services.incidents_of(monitor, only_open=only_open), request
        )
    (page,) = [query["sql"] for query in captured]
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {page}")
        ((plan,),) = cursor.fetchall()
    return touched(plan[0]["Plan"])


def touched(node: dict[str, Any]) -> int:
    here = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
    return int(max([here, *map(touched, node.get("Plans", []))]))
