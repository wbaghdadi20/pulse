"""What a page of one destination's deliveries reads: its own rows only, however many
of other destinations are newer (docs/adr/0011)."""

import pytest
from django.db import connection

from notifications.models import Delivery, Destination
from notifications.views import DeliveryListView
from tests.conftest import create_destination
from tests.plans import A_PAGE, most_rows_read

NOTIFICATIONS = """
INSERT INTO notifications (public_id, kind, payload, dedup_key, ordering_key,
                           group_key, sequence, closes, occurred_at)
SELECT gen_random_uuid(), 'incident.opened', '{}', 'alert:' || n, 'incident:' || n,
       'monitor:1', 1, false, now()
FROM generate_series(1, 100000) AS n
"""
A_DELIVERY_EACH = """
INSERT INTO deliveries (public_id, notification_id, destination_id, ordering_key,
                        sequence, status, sent_at, next_attempt_at, age_from)
SELECT gen_random_uuid(), id,
       CASE WHEN row_number() OVER (ORDER BY id) <= 20000 THEN %s
            ELSE (%s::bigint[])[1 + id %% %s] END,
       ordering_key, 1, 'sent', now(), now(), now()
FROM notifications ORDER BY id
"""


@pytest.fixture
def busy(committed) -> Destination:
    """A fifth of all deliveries, none of the newest."""
    busy = create_destination("busy")
    others = [create_destination(f"d{n}").pk for n in range(10)]
    with connection.cursor() as cursor:
        cursor.execute(NOTIFICATIONS)
        cursor.execute(A_DELIVERY_EACH, [busy.pk, others, len(others)])
        cursor.execute("VACUUM ANALYZE notifications")
        cursor.execute("VACUUM ANALYZE deliveries")
    return busy


def test_a_page_of_a_destination_reads_its_own_rows_however_many_are_newer(busy):
    middle = Delivery.objects.filter(destination=busy).order_by("pk")[5_000].pk

    read = {
        str(query): most_rows_read(DeliveryListView, **query)
        for query in (
            {},
            {"destination": busy.pk},
            {"destination": busy.pk, "before": middle},
        )
    }

    assert max(read.values()) <= A_PAGE, read
