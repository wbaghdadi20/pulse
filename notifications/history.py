"""What a purge leaves of the delivery history: every notification, delivery and
attempt stays, with the columns of CLEARED emptied and every other one kept
(docs/adr/0059, "Delivery history after a purge")."""

from datetime import datetime
from typing import Any

from django.db.models import Model, QuerySet

from .models import Delivery, DeliveryAttempt, Notification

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
