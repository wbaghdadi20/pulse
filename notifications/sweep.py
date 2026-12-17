"""The sweep (docs/adr/0062): a delivery whose queue message was lost is queued again.
It changes no row; the claim decides what each message does: send it, take it over,
skip it or let it expire."""

import logging
import time
from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef

from core.db import database_clock

from . import deliveries
from .models import WAITING, Delivery, DeliveryStatus

log = logging.getLogger(__name__)

# Past its due time by this much, a pending delivery's message is taken as lost.
OVERDUE = timedelta(minutes=2)
# Of each kind, per organization and run, the oldest first; the rest wait a minute.
BATCH = 1000
# Hard only: a soft limit's exception would be caught by in_each_organization.
SWEEP_TIME_LIMIT_S = 60


def sweep() -> int:
    """In the organization the connection is in: queue the overdue deliveries, then
    those whose worker died. How many were queued."""
    started = time.perf_counter()
    now = database_clock()
    heads = overdue_heads(now)
    leases = lost_leases(now)
    if not heads and not leases:
        return 0
    queued = deliveries.queue(heads + leases)
    log.info(
        "deliveries_swept: %s overdue, %s lease expired",
        len(heads),
        len(leases),
        extra={
            "overdue": len(heads),
            "lease_expired": len(leases),
            "duration_ms": round((time.perf_counter() - started) * 1000),
        },
    )
    return queued


def overdue_heads(now: datetime) -> list[int]:
    """Pending, due for OVERDUE already, and waiting for no earlier delivery of its
    order: one that waits is queued when the one before it ends."""
    earlier = Delivery.objects.filter(
        destination_id=OuterRef("destination_id"),
        ordering_key=OuterRef("ordering_key"),
        sequence__lt=OuterRef("sequence"),
        status__in=WAITING,
    )
    return list(
        Delivery.objects.filter(
            status=DeliveryStatus.PENDING,
            next_attempt_at__lte=now - OVERDUE,
            notification__content_purged_at__isnull=True,
        )
        .exclude(Exists(earlier))
        .order_by("next_attempt_at", "pk")
        .values_list("pk", flat=True)[:BATCH]
    )


def lost_leases(now: datetime) -> list[int]:
    """Being sent, with a lease that ran out: the lease outlives the attempt's hard
    limit, so its worker died."""
    return list(
        Delivery.objects.filter(
            status=DeliveryStatus.SENDING, lease_expires_at__lte=now
        )
        .order_by("lease_expires_at", "pk")
        .values_list("pk", flat=True)[:BATCH]
    )
