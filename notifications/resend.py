"""Sending a failed or expired delivery again, by an owner or admin: a new cycle of
attempts on the same row, its earlier attempts kept and its id unchanged; an
incident's ending follows its opening. Counted per organization
(docs/adr/0063-ping-delivery-log-and-manual-retry.md)."""

import logging
import time
from collections.abc import Callable
from typing import Any

from django.db import transaction

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core import ratelimit
from core.errors import TooManyAttemptsError
from orgs import policy
from orgs.limits import limits_of
from orgs.models import Organization
from orgs.policy import Action, Actor
from orgs.tenancy import current_schema, on_commit

from . import deliveries
from .deliveries import Ending, ItsOrder
from .errors import DeliveryNotFound, DestinationGone, NotRetried, RetryRefused
from .models import WAITING, Delivery, DeliveryStatus, DestinationStatus

log = logging.getLogger(__name__)

HOUR_S = 3600
counts_clock: Callable[[], float] = time.time
# What a `delivery.retried` entry keeps of a cycle: codes and counts, never its error
# text, which a purge clears from the delivery and its attempts but not from the
# entry (docs/adr/0059). The log reads that error from the cycle's last attempt.
NEW_CYCLE: dict[str, Any] = {
    "status": DeliveryStatus.PENDING,
    "reason": "",
    "last_status_code": None,
    "cycle_attempts": 0,
}
SUPERSEDING = (DeliveryStatus.SENDING, DeliveryStatus.SENT)


def retry_delivery(actor: Actor, pk: int) -> None:
    """Pending again, queued after the commit. Checked once before it is counted, so
    a refused retry spends no count, then again under the locks."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    _refuse_unless_retryable(pk, deliveries.its_order(pk, locked=False))
    _count()
    with transaction.atomic():
        order = deliveries.its_order(pk, locked=True)
        retryable = _refuse_unless_retryable(pk, order)
        deliveries.rearm(retryable.delivery)
        ending = deliveries.bring_the_ending(retryable)
        _record(actor, retryable.delivery, ending)
        on_commit(lambda: deliveries.queue([pk]))
    log.info(
        "delivery_retry_requested: %s",
        pk,
        extra={
            "delivery": pk,
            "membership_id": actor.membership_id,
            "endings_rearmed": [row.pk for row in ending.rearmed],
            "ending_made": ending.made.pk if ending.made else None,
        },
    )


def _refuse_unless_retryable(pk: int, order: ItsOrder | None) -> ItsOrder:
    if order is None:
        raise DeliveryNotFound(pk)
    if order.destination.deleted_at is not None:
        raise DestinationGone(pk, order.destination.pk)
    refusal = _refusal(order)
    if refusal is not None:
        raise RetryRefused(pk, refusal)
    return order


def _refusal(order: ItsOrder) -> NotRetried | None:
    status = order.delivery.status
    if status in WAITING:
        return NotRetried.IN_PROGRESS
    if status == DeliveryStatus.SENT:
        return NotRetried.ALREADY_SENT
    if status == DeliveryStatus.SKIPPED:
        return NotRetried.NOT_RETRYABLE
    if order.content_purged:
        return NotRetried.CONTENT_PURGED
    if order.destination.status != DestinationStatus.ACTIVE:
        return NotRetried.DESTINATION_INACTIVE
    if any(row.status in SUPERSEDING for row in order.later):
        return NotRetried.SUPERSEDED
    return None


def _count() -> None:
    # In any state: one deleted meanwhile lets this request finish (docs/adr/0061).
    org = Organization.objects.get(schema_name=current_schema())
    with ratelimit.fail_closed():
        decision = ratelimit.fixed_window(
            f"delivery-retry:{current_schema()}",
            limits_of(org).manual_retries_per_hour,
            counts_clock(),
            window_s=HOUR_S,
        )
    if not decision.allowed:
        raise TooManyAttemptsError(
            decision.retry_after, limit="manual_retries_per_hour"
        )


def _record(actor: Actor, delivery: Delivery, ending: Ending) -> None:
    """The cycle that ended, read under the lock before the retry: the delivery
    log's `cycles` are read from these entries. An ending re-armed with it is the
    system's, as a consequence (docs/adr/0044, D9)."""
    cascade: dict[str, Any] = {}
    if ending.rearmed:
        cascade["endings_rearmed"] = [row.pk for row in ending.rearmed]
    if ending.made is not None:
        cascade["ending_made"] = ending.made.pk
    audit.record(
        actor,
        Audited.DELIVERY_RETRIED,
        Target.delivery(delivery),
        before=_ended_cycle(delivery),
        after=NEW_CYCLE | cascade,
    )
    for row in ending.rearmed:
        audit.record(
            audit.SYSTEM,
            Audited.DELIVERY_RETRIED,
            Target.delivery(row),
            before=_ended_cycle(row),
            after=NEW_CYCLE,
        )


def _ended_cycle(delivery: Delivery) -> dict[str, Any]:
    """`attempts` is kept as it was: the last attempt of the cycle that ended."""
    return {name: getattr(delivery, name) for name in NEW_CYCLE} | {
        "attempts": delivery.attempts
    }
