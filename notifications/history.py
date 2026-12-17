"""What a purge leaves of the delivery history: every notification, delivery and
attempt stays, with the columns of CLEARED emptied and every other one kept
(docs/adr/0059, "Delivery history after a purge")."""

from collections import Counter
from datetime import datetime
from typing import Any

from django.db.models import Model, QuerySet

from .models import Delivery, DeliveryAttempt, DeliveryStatus, Notification

CLEARED: dict[type[Model], dict[str, Any]] = {
    Notification: {"payload": {}},
    Delivery: {"last_error": ""},
    DeliveryAttempt: {"error": "", "target_shown": ""},
}


def strip_notifications(rows: QuerySet[Notification], at: datetime) -> int:
    """Its monitor's purge only: a notification is shared by every destination it
    went to. Marked, so that it is never sent again."""
    return rows.update(content_purged_at=at, **CLEARED[Notification])


def strip_deliveries(rows: QuerySet[Delivery]) -> int:
    return rows.update(**CLEARED[Delivery])


def strip_attempts(rows: QuerySet[DeliveryAttempt]) -> int:
    return rows.update(**CLEARED[DeliveryAttempt])


# --- what a purge waits for and counts ----------------------------------------------

type DeliveryRow = tuple[str, datetime | None]


def delivery_rows(rows: QuerySet[Delivery]) -> list[DeliveryRow]:
    """Status and lease of each, in id order (the lock order when `rows` locks)."""
    return list(rows.order_by("pk").values_list("status", "lease_expires_at"))


def in_flight(rows: list[DeliveryRow], now: datetime) -> bool:
    """One being sent under a lease that still holds: its worker may hold the
    content."""
    return any(
        status == DeliveryStatus.SENDING and lease is not None and lease > now
        for status, lease in rows
    )


def delivery_counts(rows: list[DeliveryRow], now: datetime) -> dict[str, int]:
    statuses = Counter(status for status, _ in rows)
    unfinished = statuses[DeliveryStatus.PENDING] + sum(
        status == DeliveryStatus.SENDING and lease is not None and lease <= now
        for status, lease in rows
    )
    return {
        "deliveries_ended": unfinished,
        "deliveries_failed": statuses[DeliveryStatus.FAILED],
        "deliveries_expired": statuses[DeliveryStatus.EXPIRED],
    }
