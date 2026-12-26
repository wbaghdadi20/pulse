"""When each monitor was monitored, and at which interval (docs/adr/0065). The
trigger of migration 0037 writes the periods; this adds the one stop it cannot see."""

from datetime import datetime

from django.db import connection

from .models import Monitor

RESUME = """
WITH ended AS (
    UPDATE monitor_interval_periods SET until = greatest(since, %(stopped)s)
    WHERE until IS NULL AND monitor_id = ANY(%(monitors)s)
    RETURNING monitor_id, interval_s, until
)
INSERT INTO monitor_interval_periods (monitor_id, interval_s, since)
SELECT monitor_id, interval_s, greatest(until, %(resumed)s) FROM ended
"""


def resume(stopped: datetime, resumed: datetime) -> None:
    """In the organization's schema and the transaction that restores it: nothing was
    monitored from its deletion (`stopped`) until `resumed`, so each open period ends
    at the first and another opens at the second.

    The monitors are locked before their periods, and in a statement of their own, as
    every other writer does: the previous release still changes a deleted
    organization's (docs/adr/0061), and one of the two then sees all the other wrote."""
    live = Monitor.objects.select_for_update(no_key=True).order_by("pk")
    monitors = list(live.values_list("pk", flat=True))
    with connection.cursor() as cursor:
        cursor.execute(
            RESUME, {"stopped": stopped, "resumed": resumed, "monitors": monitors}
        )
