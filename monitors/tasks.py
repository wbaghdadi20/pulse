"""Celery tasks: thin wrappers that load a row and call the service the API uses.

Arguments cross the broker as JSON, so tasks take ids, never model instances, and
load the row fresh: it may have changed since the message was queued.
"""

from typing import Any

import redis
from celery import Task, shared_task
from celery.signals import task_failure, task_postrun
from celery.utils.log import get_task_logger
from django.db import transaction
from django.db.models.expressions import RawSQL

from orgs.tenancy import current_organization, current_schema, in_each_organization

from . import alerting, locks, progress, retention, rollup, services
from .errors import MonitorNotFound
from .models import MAX_TIMEOUT_S, Alert, Monitor

log = get_task_logger(__name__)

# probe gives up once timeout_s has passed in total, but only between reads: a
# connect and a first read that each take almost timeout_s add up to twice that.
# Celery kills anything slower, and the lock outlives the kill, so a lock can
# never expire under a check that is still running.
CHECK_TIME_LIMIT_S = 2 * MAX_TIMEOUT_S + 15
CHECK_LOCK_TTL_S = CHECK_TIME_LIMIT_S + 15


# Hard only: a soft limit's exception would be caught by in_each_organization.
TICK_TIME_LIMIT_S = 60


@shared_task(time_limit=TICK_TIME_LIMIT_S)
def enqueue_due_checks() -> int:
    queued = sum(in_each_organization("enqueue_due_checks", _enqueue_due_checks))
    log.info("queued %d checks", queued)
    return queued


def _enqueue_due_checks() -> int:
    due = services.claim_due_monitors()
    if due:
        _record_queued()
    for monitor_id, interval_s in due:
        # Not picked up within its interval: the next slot's message replaces it.
        run_check.apply_async(args=(monitor_id,), expires=interval_s)
    return len(due)


def _record_queued() -> None:
    """Before the messages: a check that ends at once must find it to delete. The
    slots are claimed already, so a Redis that fails here never stops them."""
    try:
        progress.queued()
    except redis.RedisError:
        log.warning("could not record queued checks for /ready/pipeline", exc_info=True)


@shared_task(time_limit=CHECK_TIME_LIMIT_S)
def run_check(monitor_id: int) -> None:
    """Check one monitor, unless another worker is checking it right now."""
    key = lock_key(monitor_id)
    token = locks.acquire(key, CHECK_LOCK_TTL_S)
    if token is None:
        log.info("monitor %d is already being checked, skipping", monitor_id)
        return
    try:
        _check(monitor_id)
    finally:
        _release(key, token, monitor_id)


def _release(key: str, token: str, monitor_id: int) -> None:
    """Whatever comes of it, the check is recorded: Redis failing here leaves the
    lock to its expiry."""
    try:
        released = locks.release(key, token)
    except redis.RedisError as exc:
        log.warning(
            "monitor %d: the lock was not released (%s); it expires within %d s",
            monitor_id,
            type(exc).__name__,
            CHECK_LOCK_TTL_S,
        )
        return
    if not released:
        log.warning(
            "monitor %d: the lock expired before the check finished", monitor_id
        )


# Celery 5.7 sends task_failure from the worker's main process when it kills a
# task at its hard time limit (worker/request.py, on_timeout): no task_postrun then.
@task_postrun.connect
@task_failure.connect
def a_check_ended(sender: Task[Any, Any] | None = None, **kwargs: Any) -> None:
    if sender is not None and sender.name == run_check.name:
        progress.finished()


def lock_key(monitor_id: int) -> str:
    """Ids repeat across organizations; the schema keeps their locks apart."""
    return f"lock:{current_schema()}:monitor:{monitor_id}"


def _check(monitor_id: int) -> None:
    try:
        monitor = Monitor.objects.select_related("team").get(pk=monitor_id)
    except Monitor.DoesNotExist:
        log.info("monitor %d was deleted before its check ran", monitor_id)
        return
    try:
        result = services.check_monitor(monitor)
    except MonitorNotFound:
        log.info("monitor %d was deleted before its check ran", monitor_id)
        return
    log.info(
        "monitor %d outcome=%s error=%s",
        monitor_id,
        result["outcome"],
        result["error_type"],
    )


@shared_task
def roll_up_checks() -> None:
    """Sum up the hours that are over and the days they complete, then delete the
    checks, hours and days kept long enough (rollup.hourly). Beat calls this hourly.
    Safe to run twice, or twice at once: hours are upserted (retention.py), days
    inserted once (daily.py)."""
    done = [
        counts
        for counts in in_each_organization("roll_up_checks", _roll_up)
        if counts is not None
    ]
    log.info(
        "rolled up %d monitor hours and %d monitor days, deleted %d checks, %d old "
        "hours and %d old days",
        *(sum(counts[column] for counts in done) for column in range(5)),
    )


def _roll_up() -> tuple[int, int, int, int, int] | None:
    counts = rollup.hourly()
    if counts is None:
        org = current_organization()
        log.warning(
            "roll_up_checks skipped %s (%s): waited %d ms for a lock; the next run "
            "catches up",
            org.slug,
            org.public_id,
            retention.ROLL_UP_LOCK_TIMEOUT_MS,
        )
    return counts


@shared_task
def send_alert(alert_id: int) -> None:
    """A message of the previous release (ADR 0041): an alert it made and had not
    sent yet goes to the destinations now (docs/adr/0054). Removed with the alerts'
    old columns in the next release."""
    with transaction.atomic():
        alert = (
            Alert.objects.select_for_update(of=("self",))
            .select_related("incident__monitor")
            # The previous release's column, still in the table for one release.
            .annotate(old_status=RawSQL('"alerts"."status"', ()))
            .filter(pk=alert_id)
            .first()
        )
        if alert is None:
            log.info("alert %d no longer exists", alert_id)
            return
        if alert.notification_id is not None or alert.old_status != "pending":
            log.info("alert %d needs nothing from an earlier release", alert_id)
            return
        alerting.notify_alert(alert)
    log.info("alert %d from an earlier release handed to deliveries", alert_id)
