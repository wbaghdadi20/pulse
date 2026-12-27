"""An opening that reached none of its destinations goes to its fallback ones, once
(docs/adr/0070, "The fallback"). A worker asks after each attempt that sent nothing;
the sweep asks for whatever no worker decided.

Deciding locks what the opening is about, then writes `fallback_at` and the new
deliveries in the same transaction. It waits for no lock: what is held is left to the
next sweep."""

import logging
import time
from datetime import datetime, timedelta
from enum import StrEnum

from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from redis.exceptions import RedisError

from core.db import database_clock
from orgs.tenancy import current_schema, in_each_organization, in_public, on_commit

from . import deliveries, services
from .models import (
    WAITING,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    NoFallback,
    Notification,
    Reason,
    Scope,
)
from .router import Backups, router

log = logging.getLogger(__name__)

# From the first attempt at any of its destinations.
FALLBACK_AFTER = timedelta(minutes=5)
# Decided per organization and turn, the oldest first; the rest wait for its next one.
BATCH = 20
# From the sweep's start, half its hard limit: no organization's turn begins later,
# except the first of the pass.
DECIDE_FOR_S = 30
LAST_TURN = "fallback:last-turn"
LAST_TURN_KEPT_S = 3600


class CameTo(StrEnum):
    """What became of the fallback deliveries of an opening, as they are now."""

    PENDING = "pending"
    SENT = "sent"
    NOT_SENT = "not_sent"


def reached_nobody(now: datetime) -> QuerySet[Notification]:
    """The openings not decided yet that no destination was sent, and either none is
    still tried or the first try is FALLBACK_AFTER old. Somebody's own destination
    counts for nothing here: it neither reaches the team nor starts its five minutes.
    One routed to nobody is not among them, nor one an organization's restore ended,
    whoever it was for (docs/adr/0061)."""
    shared = deliveries.shared(OuterRef("pk"))
    from_before_a_restore = Delivery.objects.filter(
        notification=OuterRef("pk"), reason=Reason.ORGANIZATION_WAS_DELETED
    )
    tried_long_ago = DeliveryAttempt.objects.filter(
        delivery__notification=OuterRef("pk"),
        number=1,
        started_at__lte=now - FALLBACK_AFTER,
    ).exclude(delivery__destination__scope=Scope.PERSONAL)
    return Notification.objects.filter(
        Exists(shared),
        ~Exists(deliveries.reached(OuterRef("pk"))),
        ~Exists(from_before_a_restore),
        ~Exists(shared.filter(status__in=WAITING)) | Exists(tried_long_ago),
        closes=False,
        fallback_at__isnull=True,
        content_purged_at__isnull=True,
    )


def came_to(notification: Notification) -> CameTo | NoFallback | None:
    """From its deliveries, prefetched, or why it has none; None when nothing was
    decided. An ending's: those of whoever was told its opening as a fallback."""
    its = {row.status for row in notification.deliveries.all() if row.fallback}
    if DeliveryStatus.SENT in its:
        return CameTo.SENT
    if its & set(WAITING):
        return CameTo.PENDING
    if its:
        return CameTo.NOT_SENT
    reason = notification.fallback_reason
    return NoFallback(reason) if reason else None


def after_unsent(delivery_id: int) -> None:
    """A worker's attempt or claim of it ended without sending."""
    opening = (
        reached_nobody(database_clock())
        .filter(deliveries=delivery_id)
        .values_list("pk", flat=True)
        .first()
    )
    if opening is not None:
        decide(opening)


def sweep() -> int:
    """In the organization the connection is in: how many were decided. One that
    fails is logged, and the others go on."""
    found = (
        reached_nobody(database_clock())
        .filter(pk__in=router().openings_under_way())
        .order_by("pk")
        .values_list("pk", flat=True)[:BATCH]
    )
    decided = 0
    for pk in found:
        try:
            decided += decide(pk)
        except Exception:
            log.exception(
                "fallback_not_decided: notification %s", pk, extra={"notification": pk}
            )
    return decided


def sweep_everywhere(started: float) -> None:
    """The sweep's second pass, over every organization, until its time is up;
    `started`, on `time.perf_counter`, is when the sweep did. One organization at least
    has its turn, and the next pass starts after the last that began one, also when
    the sweep was killed in it."""
    began = time.perf_counter()
    turns = decided = left = 0

    def turn() -> None:
        nonlocal turns, decided, left
        if turns and time.perf_counter() - started >= DECIDE_FOR_S:
            left += 1
            return
        turns += 1
        _remember(current_schema())
        decided += sweep()

    try:
        in_each_organization("decide_fallbacks", turn, after=_last_turn())
    finally:
        if decided or left:
            log.info(
                "fallbacks_swept: %s decided, %s organizations left",
                decided,
                left,
                extra={
                    "decided": decided,
                    "left": left,
                    "duration_ms": round((time.perf_counter() - began) * 1000),
                },
            )


def _last_turn() -> str | None:
    """The schema of the organization that began the last turn. Lost with Redis: the
    next pass starts with the oldest organization."""
    try:
        last: str | None = cache.get(LAST_TURN)
    except RedisError:
        return None
    return last


def _remember(schema: str) -> None:
    """Under public's key, where the next pass looks: a turn is in its organization."""
    try:
        with in_public():
            cache.set(LAST_TURN, schema, LAST_TURN_KEPT_S)
    except RedisError as exc:
        log.warning("fallback_turn_not_kept: %s", type(exc).__name__)


def decide(notification_id: int) -> bool:
    """Whether this call decided it. Also decided with nobody to tell, or when it is
    too old to be sent to anybody: nothing asks again."""
    with transaction.atomic():
        backups = router().fallback_for(notification_id)
        if backups is None:
            return False
        now = database_clock()
        opening = Notification.objects.get(pk=notification_id)
        if opening.occurred_at + deliveries.max_age() <= now:
            backups = Backups([], NoFallback.TOO_OLD)
        ours = (
            reached_nobody(now)
            .filter(pk=notification_id)
            .update(fallback_at=now, fallback_reason=backups.reason or "")
        )
        if not ours:
            return False
        ids = [
            delivery.pk
            for delivery in services.deliver(
                opening,
                dict.fromkeys(backups.destination_ids),
                fallback=backups.destination_ids,
            )
        ]
        on_commit(
            lambda: log.info(
                "fallback_decided: notification %s, %s deliveries",
                notification_id,
                len(ids),
                extra={"notification": notification_id, "deliveries": ids},
            )
        )
    return True
