"""Celery tasks: thin wrappers that load a row and call the service the API uses.

Arguments cross the broker as JSON, so tasks take ids, never model instances, and
load the row fresh: it may have changed since the message was queued.
"""

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, NamedTuple

import redis
from celery import Task, shared_task
from celery.app.task import Context
from celery.exceptions import TimeLimitExceeded
from celery.signals import task_failure, task_postrun, task_revoked, task_success
from celery.utils.log import get_task_logger
from django.db import InterfaceError, OperationalError, connection, transaction
from django.db.models.expressions import RawSQL
from django.utils import timezone

from core.db import statements_timed_out
from orgs.tenancy import current_organization, current_schema, in_each_organization

from . import (
    alerting,
    claims,
    folding,
    locks,
    progress,
    retention,
    rollup,
    services,
    shares,
)
from .claims import Slot
from .errors import MonitorNotFound
from .models import MAX_TIMEOUT_S, Alert, CheckOutcome, Monitor
from .shares import HeldBack

log = get_task_logger(__name__)

# probe gives up once timeout_s has passed in total, but only between reads: a
# connect and a first read that each take almost timeout_s add up to twice that.
# Celery kills anything slower, and the lock outlives the kill, so a lock can
# never expire under a check that is still running.
CHECK_TIME_LIMIT_S = 2 * MAX_TIMEOUT_S + 15
CHECK_LOCK_TTL_S = CHECK_TIME_LIMIT_S + 15
# The header of a message whose monitor holds a slot. A header, not an argument: the
# previous release's worker runs the message too.
HOLDS_A_SLOT = "holds_a_slot"
# The header of a lent slot's message: when the slot runs out, which names it to free it.
LENT_UNTIL = "lent_until"
# How long a queued check may wait for a process and still start (docs/adr/0069).
QUEUED_AT_MOST_S = 600
# With so many messages waiting the tick queues none: a message stays in Redis until a
# worker takes it, expired or not (docs/adr/0069).
QUEUE_FULL_AT = 5000

# A check that waits longer than this behind its own organization's is held back: the
# lateness docs/adr/0069 promises everyone else. Said in the log once in SAID_EVERY_S
# for each organization.
HELD_BACK_AFTER_S = 10
SAID_EVERY_S = 300

# Hard only: a soft limit's exception would be caught by in_each_organization.
TICK_TIME_LIMIT_S = 60
# The hours and days of a large organization in one statement each. Until the next run.
ROLL_UP_STATEMENT_TIMEOUT_S = 3600


@shared_task(time_limit=TICK_TIME_LIMIT_S)
def enqueue_due_checks() -> int:
    """All organizations or none: stopping on the way would always leave out the last."""
    waiting = _queue_length()
    if waiting >= QUEUE_FULL_AT:
        log.warning(
            "%d messages wait for the worker, no check queued: monitors stay due",
            waiting,
        )
        _record_queued()
        _record_the_tick()
        return 0
    began = monotonic()
    try:
        visits = in_each_organization("enqueue_due_checks", _enqueue_due_checks)
    finally:
        _record_the_tick()
    _note(visits, took_s=monotonic() - began)
    queued = sum(visit.queued for visit in visits)
    log.info("queued %d checks", queued)
    return queued


@dataclass(frozen=True)
class Visit:
    schema: str
    queued: int
    active: bool
    held_back: HeldBack | None


def _note(visits: list[Visit], *, took_s: float) -> None:
    active = [visit.schema for visit in visits if visit.active]
    held_back = [visit.held_back for visit in visits if visit.held_back is not None]
    try:
        shares.note(active[0] if len(active) == 1 else None, held_back, took_s=took_s)
    except redis.RedisError:
        log.warning("could not note who is alone or held back", exc_info=True)


def _queue_length() -> int:
    app = run_check.app
    with app.connection_for_write() as broker:
        channel: Any = broker.default_channel
        queue = channel.queue_declare(app.conf.task_default_queue)
    return int(queue.message_count)


def _enqueue_due_checks() -> Visit:
    claimed = claims.claim_due()
    # Slots held by an earlier claim too: were the worker stopped, only the checks
    # already queued would say so.
    if claimed.in_use:
        _record_queued()
    _queue(claimed.slots)
    return Visit(
        schema=current_schema(),
        queued=len(claimed.slots),
        active=claimed.active,
        held_back=_held_back(claimed),
    )


# When this process, the scheduler's only one, last said it of each organization.
_said_at: dict[str, float] = {}


def _held_back(claimed: claims.Claimed) -> HeldBack | None:
    if claimed.allowed is None or claimed.in_use < claimed.allowed:
        return None
    left = claims.left_due(longer_than=timedelta(seconds=HELD_BACK_AFTER_S))
    if not left.checks:
        return None
    waited_s = int(left.first_for.total_seconds())
    said_at = _said_at.get(current_schema())
    if said_at is None or monotonic() - said_at >= SAID_EVERY_S:
        _said_at[current_schema()] = monotonic()
        log.warning(
            "checks held back: %d due over %d s ago wait behind the organization's own "
            "%d, the first for %d s",
            left.checks,
            HELD_BACK_AFTER_S,
            claimed.in_use,
            waited_s,
        )
    return HeldBack(1, left.checks, waited_s)


def _queue(slots: list[Slot]) -> None:
    for n, slot in enumerate(slots):
        try:
            run_check.apply_async(
                args=(slot.monitor_id,),
                headers={HOLDS_A_SLOT: "1"}
                | ({LENT_UNTIL: slot.held_until.isoformat()} if slot.lent else {}),
                expires=QUEUED_AT_MOST_S,
            )
        except Exception:
            # No message will start these: due again at the next tick.
            claims.free(slots[n:])
            raise


def _record_queued() -> None:
    """Before the messages: a check that ends at once must find it to delete. The
    slots are claimed already, so a Redis that fails here never stops them."""
    try:
        progress.queued()
    except redis.RedisError:
        log.warning("could not record queued checks for /ready/pipeline", exc_info=True)


class Checked(NamedTuple):
    monitor_id: int
    outcome: str
    error_type: str | None
    timeout_s: int
    next_due_at: datetime | None


def _record_the_tick() -> None:
    try:
        progress.ticked()
    except redis.RedisError:
        log.warning("could not record the tick for /ready/pipeline", exc_info=True)


@shared_task(bind=True, time_limit=CHECK_TIME_LIMIT_S)
def run_check(self: Task[Any, Any], monitor_id: int) -> Checked | None:
    """Check one monitor, unless another worker is checking it right now, then queue
    the organization's next due one in its place."""
    lent = _lent_slot(self, monitor_id)
    if lent is not None and not shares.lending():
        log.info("monitor %d: its lent slot is wanted back, not started", monitor_id)
        _pass_on(lent, claimed=True, again=False)
        return None
    return _check_in_its_slot(monitor_id, claimed=_holds_a_slot(self))


def _holds_a_slot(task: Task[Any, Any]) -> bool:
    """False: the previous release queued it, or it is called in place."""
    # With Redis, the message's headers arrive merged into the request.
    return bool(getattr(task.request, HOLDS_A_SLOT, False))


def _lent_slot(task: Task[Any, Any], monitor_id: int) -> Slot | None:
    until = getattr(task.request, LENT_UNTIL, None)
    if until is None:
        return None
    return Slot(monitor_id, datetime.fromisoformat(until))


def _check_in_its_slot(monitor_id: int, *, claimed: bool) -> Checked | None:
    """The slot passes on once the monitor's lock is free: the next message may be this
    monitor's own, and a free process takes it at once."""
    slot, ran, again = None, True, False
    try:
        with _one_at_a_time(monitor_id) as mine:
            if not mine:
                ran = False
                return None
            slot = claims.start(monitor_id, claimed=claimed)
            if slot is None:
                log.info("monitor %d is not due or holds no slot, skipping", monitor_id)
                ran = False
                return None
            return _check(monitor_id, slot)
    except MonitorNotFound:
        log.info("monitor %d was deleted before its check ran", monitor_id)
        return None
    except OperationalError, InterfaceError:
        # Behind a lock, or the connection is lost. Any other error is Pulse's own and
        # would come back every time.
        again = True
        raise
    finally:
        if ran:
            _pass_on(slot, claimed=claimed, again=again)


@contextmanager
def _one_at_a_time(monitor_id: int) -> Iterator[bool]:
    key = lock_key(monitor_id)
    token = locks.acquire(key, CHECK_LOCK_TTL_S)
    if token is None:
        log.info("monitor %d is already being checked, skipping", monitor_id)
        yield False
        return
    try:
        yield True
    finally:
        if not locks.release(key, token):
            log.warning(
                "monitor %d: the lock expired before the check finished", monitor_id
            )


def _pass_on(slot: Slot | None, *, claimed: bool, again: bool) -> None:
    """The check ended: its slot goes to the organization's next due monitor. Not after
    a check nobody claimed: the previous release's tick queues the next one itself."""

    def work() -> None:
        if claimed:
            _queue(claims.claim_due(ended=slot, again=again).slots)
        elif slot is not None and not again:
            claims.free([slot])

    _try(work)


def _try(work: Callable[[], None]) -> None:
    """The check's own outcome stands whatever happens here: a slot not freed runs out,
    and the next tick claims what is due."""
    try:
        work()
    except Exception:
        log.warning("a check's slot was not passed on", exc_info=True)


# Celery 5.7 sends task_failure from the worker's main process when it kills a
# task at its hard time limit (worker/request.py, on_timeout): no task_postrun then.
@task_postrun.connect
@task_failure.connect
def a_check_ended(sender: Task[Any, Any] | None = None, **kwargs: Any) -> None:
    if _is_a_check(sender):
        progress.finished()


@task_success.connect
def a_check_was_made(
    sender: Task[Any, Any] | None = None,
    result: Checked | None = None,
    runtime: float = 0,
    **kwargs: Any,
) -> None:
    """`runtime` is the whole task's, what came before and after the check included."""
    if sender is None or not _is_a_check(sender) or result is None:
        return
    late = result.next_due_at is not None and timezone.now() >= result.next_due_at
    # Longer than its target may take: held up in Pulse itself, which no row says.
    held_up = runtime > result.timeout_s
    routine = result.outcome == CheckOutcome.UP and not held_up and not late
    log.log(
        logging.DEBUG if routine else logging.INFO,
        "monitor %d outcome=%s error=%s in %.1f s%s",
        result.monitor_id,
        result.outcome,
        result.error_type,
        runtime,
        ", after its next check was due" if late else "",
    )


_last_killed: str | None = None


# For a kill, a lost process and an expired message, Celery's own line has at most
# the task's id, and no other line ties that id to a monitor.
@task_failure.connect
def a_check_failed(
    sender: Task[Any, Any] | None = None,
    task_id: str | None = None,
    args: Sequence[Any] = (),
    exception: BaseException | None = None,
    **kwargs: Any,
) -> None:
    global _last_killed
    if _is_a_check(sender):
        # Celery sends a kill at the hard limit twice in a row: on_failure, on_timeout.
        if isinstance(exception, TimeLimitExceeded):
            if task_id == _last_killed:
                return
            _last_killed = task_id
        log.error(
            "monitor %s: its check ended without a result: %r", _named(args), exception
        )


@task_revoked.connect
def a_check_was_discarded(
    sender: Task[Any, Any] | None = None,
    request: Context | None = None,
    expired: bool = False,
    **kwargs: Any,
) -> None:
    if _is_a_check(sender) and expired and request is not None:
        log.warning(
            "monitor %s: the message for its check waited too long in the queue and "
            "was dropped",
            _named(request.args or ()),
        )


def _is_a_check(sender: Task[Any, Any] | None) -> bool:
    return sender is not None and sender.name == run_check.name


def _named(args: Sequence[Any]) -> Any:
    return args[0] if args else "unknown"


def lock_key(monitor_id: int) -> str:
    """Ids repeat across organizations; the schema keeps their locks apart."""
    return f"lock:{current_schema()}:monitor:{monitor_id}"


def _check(monitor_id: int, slot: Slot) -> Checked:
    try:
        monitor = Monitor.objects.select_related("team").get(pk=monitor_id)
    except Monitor.DoesNotExist:
        raise MonitorNotFound(monitor_id) from None
    result = services.check_monitor(monitor)
    return Checked(
        monitor_id,
        result["outcome"],
        result["error_type"],
        monitor.timeout_s,
        slot.next_due_at,
    )


@shared_task
def roll_up_checks() -> None:
    """Sum up the hours that are over and the days they complete, then delete the
    checks, hours and days kept long enough (rollup.hourly), and fold the interval
    changes of those hours (folding.fold). Beat calls this hourly.
    Safe to run twice, or twice at once: hours are upserted (retention.py), days
    inserted once (daily.py)."""
    with statements_timed_out(connection, ROLL_UP_STATEMENT_TIMEOUT_S * 1000):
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
        return None
    folding.fold()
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
