"""The delivery log: every delivery with its attempts, what it is waiting for, and how
each of its cycles ended. Pulse's record of what was not sent, read through the API
(docs/adr/0063-ping-delivery-log-and-manual-retry.md). It only reads."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

from django.db.models import Prefetch, QuerySet

from audit.actions import Action as Audited
from audit.models import AuditEvent

from . import deliveries
from .errors import DeliveryNotFound
from .models import (
    ENDED,
    WAITING,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
)
from .resend import NEW_CYCLE
from .strategies import STRATEGIES, ConfirmedBy


class Filters(TypedDict, total=False):
    destination: int
    status: DeliveryStatus
    kind: str
    # On created_at: `from` included, `to` left out.
    since: datetime
    until: datetime


def _deliveries() -> QuerySet[Delivery]:
    """With what an item shows of its notification and destination, in one query.
    Never the payload or the sealed credentials."""
    return Delivery.objects.select_related("notification", "destination").defer(
        "notification__payload",
        "destination__credentials_ciphertext",
    )


def list_deliveries(filters: Filters) -> QuerySet[Delivery]:
    """Lazy: the view's keyset pages order it, newest first."""
    rows = _deliveries()
    if "destination" in filters:
        rows = rows.filter(destination_id=filters["destination"])
    if "status" in filters:
        rows = rows.filter(status=filters["status"])
    if "kind" in filters:
        rows = rows.filter(notification__kind=filters["kind"])
    if "since" in filters:
        rows = rows.filter(created_at__gte=filters["since"])
    if "until" in filters:
        rows = rows.filter(created_at__lt=filters["until"])
    return rows


def delivery_by_id(pk: int) -> Delivery:
    """With its attempts, in number order, as `attempt_rows`."""
    attempts = DeliveryAttempt.objects.order_by("number")
    try:
        return (
            _deliveries()
            .prefetch_related(Prefetch("attempt_rows", queryset=attempts))
            .get(pk=pk)
        )
    except Delivery.DoesNotExist:
        raise DeliveryNotFound(pk) from None


# --- what an item derives ------------------------------------------------------------


def confirmed_by(delivery: Delivery) -> ConfirmedBy | None:
    if delivery.status != DeliveryStatus.SENT:
        return None
    return STRATEGIES[delivery.destination.type].confirmed_by


def next_attempt_at(delivery: Delivery) -> datetime | None:
    return (
        delivery.next_attempt_at if delivery.status == DeliveryStatus.PENDING else None
    )


def retry_until(delivery: Delivery) -> datetime | None:
    """When the running cycle's retry window ends; none before its first attempt."""
    if delivery.status not in WAITING or delivery.cycle_started_at is None:
        return None
    return delivery.cycle_started_at + deliveries.window()


def expires_at(delivery: Delivery) -> datetime | None:
    """When a delivery still waiting is given up as not sent in time."""
    if delivery.status not in WAITING:
        return None
    return delivery.age_from + deliveries.max_age()


def monitor_id(delivery: Delivery) -> int | None:
    """The monitor it was about, from its notification's `group_key`
    (`monitors.alerting.group_key_for_monitor`; notifications never import monitors,
    docs/adr/0054), still there once a purge removed the monitor."""
    kind, _, key = delivery.notification.group_key.partition(":")
    return int(key) if kind == "monitor" and key.isdigit() else None


def stripped(delivery: Delivery) -> bool:
    """A purge removed its content (its monitor's) or its destination: only what
    docs/adr/0059's allowlist keeps is shown."""
    return (
        delivery.notification.content_purged_at is not None
        or delivery.destination.purged_at is not None
    )


def target_field(destination: Destination) -> str:
    """Which field an attempt's target is shown in: `url` or `to`."""
    return "url" if "url" in STRATEGIES[destination.type].fields else "to"


@dataclass(frozen=True)
class Cycle:
    """The attempts between two manual retries, and how they ended. `retried_*` are
    none for the cycle running now."""

    first_attempt: int | None
    last_attempt: int | None
    ended_status: str | None
    reason: str
    error: str
    retried_by: str | None = None
    retried_at: datetime | None = None


def cycles_of(delivery: Delivery) -> list[Cycle]:
    """Oldest first: one per manual retry, read from its `delivery.retried` entry,
    then the cycle running now, or the one that ended it."""
    entries = AuditEvent.objects.filter(
        action=Audited.DELIVERY_RETRIED, target_type="delivery", target_id=delivery.pk
    ).order_by("at", "pk")
    hidden = stripped(delivery)
    errors = {row.number: row.error for row in delivery.attempt_rows.all()}
    return [
        _ended(entry.changes, errors, entry.actor_email, entry.at, hidden)
        for entry in entries
    ] + [_current(delivery)]


def _ended(
    changes: dict[str, Any],
    errors: dict[int, str],
    retried_by: str,
    retried_at: datetime,
    hidden: bool,
) -> Cycle:
    """An entry keeps only the values a retry changed: a value it left as it was is
    the new cycle's. Its error is its last attempt's."""

    def before(name: str) -> Any:
        return changes[name]["before"] if name in changes else NEW_CYCLE[name]

    last, tried = changes["attempts"]["before"], before("cycle_attempts")
    return Cycle(
        first_attempt=last - tried + 1 if tried else None,
        last_attempt=last if tried else None,
        ended_status=before("status"),
        reason=before("reason"),
        error="" if hidden or not tried else errors.get(last, ""),
        retried_by=None if hidden else retried_by,
        retried_at=retried_at,
    )


def _current(delivery: Delivery) -> Cycle:
    tried = delivery.cycle_attempts > 0
    return Cycle(
        first_attempt=delivery.attempts - delivery.cycle_attempts + 1
        if tried
        else None,
        last_attempt=delivery.attempts if tried else None,
        ended_status=delivery.status if delivery.status in ENDED else None,
        reason=delivery.reason,
        error=delivery.last_error,
    )
