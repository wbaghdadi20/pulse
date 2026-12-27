"""What a page of a monitor's incidents reads: its own rows only, however many of other
monitors are newer (docs/adr/0011)."""

import pytest
from django.db import connection

from monitors.models import Incident, Monitor
from monitors.views import MonitorIncidentListView
from tests.conftest import create_monitor
from tests.plans import A_PAGE, most_rows_read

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
        str(query): most_rows_read(MonitorIncidentListView, noisy.pk, **query)
        for query in ({}, {"before": middle}, {"open": "true"})
    }

    assert max(read.values()) <= A_PAGE, read
