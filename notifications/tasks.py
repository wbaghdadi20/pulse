"""Sending deliveries and pings, on the `deliveries` queue (CELERY_TASK_ROUTES),
consumed only by the `deliveries` container."""

import logging
import time
import uuid
from typing import Any

from celery import Task, shared_task

from orgs import lookup
from orgs.tenancy import current_schema, in_each_organization

from . import deliveries, fallback, ping, sweep
from .models import DeliveryStatus

log = logging.getLogger(__name__)


@shared_task(bind=True, time_limit=deliveries.TIME_LIMIT_S)
def send_delivery(self: Task[Any, Any], delivery_id: int) -> None:
    """One attempt of one delivery, if it can be claimed. No Celery retry: the row is
    the state, and a retry is a new message with its countdown. A repeated message
    finds the delivery in flight or ended and does nothing, or not due and queues it
    again for its time."""
    org = lookup.serving(current_schema())
    if org is None:
        log.info(
            "delivery_not_sent_organization_inactive: %s",
            delivery_id,
            extra={"delivery": delivery_id},
        )
        return
    # The message's own limit (apply_async), else the task's: the one the worker kills at.
    hard, _soft = self.request.timelimit or (None, None)
    limit = hard or self.time_limit
    claimed = deliveries.claim(org, delivery_id, time_limit_s=limit)
    if isinstance(claimed, deliveries.Refused):
        if claimed in deliveries.AGAIN:
            deliveries.again_soon(delivery_id)
        else:
            fallback.after_unsent(delivery_id)
        return
    tried = deliveries.attempt(claimed)
    if tried is None:
        return
    outcome, duration_ms = tried
    deliveries.outcome_logged(claimed, outcome)
    if deliveries.record(claimed, outcome, duration_ms) != DeliveryStatus.SENT:
        fallback.after_unsent(delivery_id)


@shared_task(time_limit=sweep.SWEEP_TIME_LIMIT_S)
def sweep_deliveries() -> int:
    """Queue again, in every organization, the deliveries whose message was lost; then
    decide the fallbacks no worker did. In that order, and the second whatever the
    first met: no organization's alerts wait for another's fallbacks."""
    started = time.perf_counter()
    try:
        return sum(in_each_organization("sweep_deliveries", sweep.sweep))
    finally:
        fallback.sweep_everywhere(started)


@shared_task(time_limit=deliveries.TIME_LIMIT_S)
def ping_destination(destination_id: int, ping_id: str) -> None:
    """One test of a destination. Its message carries the hard limit of the
    destination's type. No retry: a lost ping is asked for again."""
    org = lookup.serving(current_schema())
    if org is None:
        log.info(
            "destination_ping_not_sent_organization_inactive: %s",
            destination_id,
            extra={"destination_id": destination_id, "ping_id": ping_id},
        )
        return
    ping.run_ping(org, destination_id, uuid.UUID(ping_id))
