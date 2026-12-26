"""A deleted destination past its purge_after. Its deliveries and their attempts
stay, stripped of their text; the notifications they belong to are not touched,
since other destinations share them. The row is deleted when no delivery and no route
names it, else emptied of its secret and configuration and kept, by name, type and
scope, for the delivery log and the routes, until none does (docs/adr/0059, 0070)."""

from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import ClockTimestamp, database_clock, delete_at_once
from orgs.purge import (
    DELIVERIES_IN_FLIGHT,
    Gone,
    Outcome,
    Preview,
    Purged,
    Step,
    Waiting,
)

from . import history
from .deliveries import end_unfinished
from .models import Delivery, DeliveryAttempt, Destination, Reason
from .router import router

# What an emptied destination no longer holds; every other column is kept.
EMPTIED: dict[str, Any] = {
    "credentials_ciphertext": None,
    "key_id": "",
    "secret_created_at": None,
    "config": {},
}


def _due_rows() -> QuerySet[Destination]:
    return Destination.objects.filter(
        deleted_at__isnull=False, purge_after__lte=ClockTimestamp()
    )


def due() -> list[int]:
    """Emptied ones still named by a delivery or a route are left out: nothing to do
    yet."""
    named = Delivery.objects.filter(destination=OuterRef("pk"))
    return list(
        _due_rows()
        .filter(
            Q(purged_at__isnull=True)
            | ~(Exists(named) | Q(pk__in=router().destinations_named()))
        )
        .order_by("purge_after", "pk")
        .values_list("pk", flat=True)
    )


def _deliveries(pk: int) -> QuerySet[Delivery]:
    return Delivery.objects.filter(destination_id=pk)


def _attempts(pk: int) -> QuerySet[DeliveryAttempt]:
    return DeliveryAttempt.objects.filter(delivery__destination_id=pk)


def purge(pk: int) -> Outcome:
    with transaction.atomic():
        row = _due_rows().select_for_update(skip_locked=True).filter(pk=pk).first()
        if row is None:
            return Gone()
        now = database_clock()
        router().lock_routes_to(row)
        rows = history.delivery_rows(_deliveries(pk).select_for_update(no_key=True))
        if rows and row.purged_at is not None:
            return Gone()
        if history.in_flight(rows, now):
            return Waiting(DELIVERIES_IN_FLIGHT)
        named_by_routes = router().destination_leaving(row)
        if named_by_routes and row.purged_at is not None:
            return Gone()
        delivery_counts = history.delivery_counts(rows, now)
        end_unfinished(_deliveries(pk), Reason.DESTINATION_DELETED)
        counts = {
            "deliveries_stripped": history.strip_deliveries(_deliveries(pk)),
            "attempts_stripped": history.strip_attempts(_attempts(pk)),
        } | delivery_counts
        if rows or named_by_routes:
            what = "emptied"
            Destination.objects.filter(pk=pk).update(purged_at=now, **EMPTIED)
        else:
            what = "deleted"
            delete_at_once(Destination.objects.filter(pk=pk))
        audit.record(
            audit.SYSTEM,
            Audited.DESTINATION_PURGED,
            Target.destination(row),
            before={"deleted_at": row.deleted_at, "purge_after": row.purge_after},
            after={"purged_at": now, "outcome": what, **counts},
        )
    return Purged(counts, what)


def preview(pk: int) -> Preview | None:
    row = _due_rows().filter(pk=pk).first()
    if row is None:
        return None
    assert row.purge_after is not None
    now = database_clock()
    rows = history.delivery_rows(_deliveries(pk))
    if history.in_flight(rows, now):
        action = f"wait: {DELIVERIES_IN_FLIGHT}"
    elif rows or router().destinations_named().filter(destination=pk).exists():
        action = "empty"
    else:
        action = "delete"
    return Preview(
        row.purge_after,
        action,
        {
            "deliveries_stripped": len(rows),
            "attempts_stripped": _attempts(pk).count(),
        }
        | history.delivery_counts(rows, now),
    )


STEP = Step("destination", due, purge, preview)
