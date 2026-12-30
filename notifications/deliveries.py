"""The delivery machine: claim a delivery under a lease, make one attempt outside any
transaction, record its result only while the lease is still ours. One machine for
every type of destination; only the strategy's `send` differs.

Locks, in this order (docs/adr/0054): the organization's claim lock (advisory), the
destination row (FOR SHARE to claim, to end one unsent and to retry by hand; FOR NO
KEY UPDATE to record, which writes its health, docs/adr/0063), then delivery rows,
then attempt rows. Every time is compared on the database's clock.
"""

import logging
import random
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    transaction,
)
from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, Value, When

from core import mail
from core.db import (
    again_if_lost,
    database_clock,
    lock_not_granted,
    time_out_lock_waits,
    violated_constraint,
)
from core.encryption import CannotDecrypt
from orgs.limits import limits_of
from orgs.models import Organization
from orgs.tenancy import on_commit

from . import messages
from . import secrets as destination_secrets
from .messages import Message
from .models import (
    WAITING,
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    DestinationType,
    Notification,
    Observed,
    Reason,
)
from .strategies import (
    STRATEGIES,
    DeliveryRef,
    Outcome,
    SendError,
    email_read_timeout_s,
)

log = logging.getLogger(__name__)

# Network steps of one attempt. A webhook or Slack: connect, then the answer. A mail:
# connect, banner, EHLO, STARTTLS, the TLS handshake, EHLO, AUTH (two reads: its
# challenge, then the answer), MAIL, RCPT, DATA, the message's end and QUIT.
WEB_STEPS = 2
MAIL_STEPS = 13


def attempt_time_limit_s(
    kind: str, timeout: int = settings.PULSE_DELIVERY_TIMEOUT_S
) -> int:
    """The hard limit on a whole attempt, each step at its timeout (they bound one step
    only), and 5 s for the rest: a mail's reservation waits up to 2 s for its lock."""
    if kind == "email":
        return int(MAIL_STEPS * email_read_timeout_s(timeout)) + 5
    return WEB_STEPS * timeout + 5


def lease_for(time_limit_s: int) -> timedelta:
    """Outlives the attempt's hard limit, so a live attempt is never taken over."""
    return timedelta(seconds=time_limit_s + 5)


TIME_LIMIT_S = attempt_time_limit_s("webhook")
LEASE = lease_for(TIME_LIMIT_S)
# pg_advisory_xact_lock's two-key form: its keys never meet core.mail's one-key lock.
CLAIM_LOCK = 7_011_988
CLAIM_LOCK_WAIT_MS = 2000
# A claim refused for pacing, or a busy lock, is tried again this much later.
AGAIN_IN_S = 2
HOUR = timedelta(hours=1)
# Retry policy: delays double from the first to the cap, each drawn between half and
# all of its value; a receiver's Retry-After is waited for up to the most.
FIRST_DELAY = timedelta(seconds=15)
MAX_DELAY = timedelta(minutes=5)
MAX_RETRY_AFTER = timedelta(minutes=60)
# A result whose connection was lost is recorded on a new one after these: Postgres is
# away 1 to 3.3 s when it restarts (docs/adr/0054).
RECORD_AGAIN_S = (0, 1, 2, 4)
# After each worker's death but the first the delay doubles to this. A message that
# killed this many in a cycle is given up, after about 8 hours (docs/adr/0054).
MAX_LOST_DELAY = timedelta(minutes=60)
MAX_LOST = 20
AUTH_REFUSALS = frozenset({401, 403})
_rng = random.Random()


class Refused(StrEnum):
    GONE = "gone"
    ENDED = "ended"  # already, or by this claim
    NOT_DUE = "not_due"  # queued again for its time
    IN_FLIGHT = "in_flight"
    WAIT_ORDER = "wait_order"  # queued when the delivery before it ends
    WAIT_PACING = "wait_pacing"  # tried again in AGAIN_IN_S
    BUSY = "busy"  # tried again in AGAIN_IN_S


AGAIN = frozenset({Refused.WAIT_PACING, Refused.BUSY})


@dataclass(frozen=True)
class Claimed:
    delivery: Delivery
    destination: Destination
    notification: Notification
    token: uuid.UUID
    number: int
    now: datetime
    thread_of: uuid.UUID | None
    organization: Organization


def counted() -> Q:
    """A delivery that counts as told: tried at least once, or still on its way."""
    return Q(attempts__gte=1) | Q(status__in=WAITING)


def window() -> timedelta:
    return timedelta(minutes=settings.PULSE_DELIVERY_RETRY_MINUTES)


def max_age() -> timedelta:
    return timedelta(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS)


# --- the claim ------------------------------------------------------------------


def claim(
    org: Organization, delivery_id: int, *, time_limit_s: int | None = None
) -> Claimed | Refused:
    """Take the delivery for one attempt, or say why not. Ends it instead when it is
    too old, its destination is gone, or its workers keep dying. The lease outlives
    `time_limit_s`, the hard limit the worker enforces on this attempt; called in
    place, the limit of the destination's type."""
    try:
        with transaction.atomic():
            time_out_lock_waits(connection, CLAIM_LOCK_WAIT_MS, transaction_only=True)
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s, %s)",
                    [CLAIM_LOCK, org.pk % 2**31],
                )
            return _claim(org, delivery_id, time_limit_s)
    except DatabaseError as exc:
        if not lock_not_granted(exc):
            raise
        log.info(
            "delivery_claim_busy: delivery %s",
            delivery_id,
            extra={"delivery": delivery_id},
        )
        _comes_again(delivery_id)
        return Refused.BUSY


def _claim(
    org: Organization, delivery_id: int, time_limit_s: int | None
) -> Claimed | Refused:
    destination_id = (
        Delivery.objects.filter(pk=delivery_id)
        .values_list("destination_id", flat=True)
        .first()
    )
    if destination_id is None:
        return Refused.GONE
    destination = _destination_for_share(destination_id)
    delivery = (
        Delivery.objects.select_for_update(no_key=True, of=("self",))
        .select_related("notification")
        .filter(pk=delivery_id)
        .first()
    )
    if delivery is None:
        return Refused.GONE
    now = database_clock()
    if delivery.status not in WAITING:
        return Refused.ENDED
    if delivery.status == DeliveryStatus.PENDING and delivery.next_attempt_at > now:
        return _not_due(delivery, now)
    lost = 0
    if delivery.status == DeliveryStatus.SENDING:
        assert delivery.lease_expires_at is not None
        if delivery.lease_expires_at > now:
            return Refused.IN_FLIGHT
        lost = _take_over(delivery, delivery.lease_expires_at, now)
    if delivery.notification.content_purged_at is not None:
        return _end(delivery, DeliveryStatus.SKIPPED, Reason.MONITOR_DELETED)
    if delivery.age_from + max_age() <= now:
        return _end(delivery, DeliveryStatus.EXPIRED, Reason.NOT_SENT_IN_TIME)
    gone = unusable(destination)
    if gone is not None:
        return _end(delivery, DeliveryStatus.SKIPPED, gone)
    if lost >= MAX_LOST:
        return _end(delivery, DeliveryStatus.FAILED, Reason.SEND_FAILED)
    if lost and delivery.next_attempt_at > now:
        _retry_when_due(delivery)
        return Refused.NOT_DUE
    if waiting_before(
        delivery.destination_id, delivery.ordering_key, delivery.sequence
    ).exists():
        log.info("delivery_waits_for_order: %s", delivery.pk, extra=_about(delivery))
        return Refused.WAIT_ORDER
    if _paced(org, delivery, now):
        # Its message comes again in AGAIN_IN_S: the sweep leaves a row due so recently.
        delivery.next_attempt_at = now
        delivery.save(update_fields=["next_attempt_at"])
        log.info("delivery_paced: %s", delivery.pk, extra=_about(delivery))
        return Refused.WAIT_PACING
    slot = _hourly_slot(org, now) or _mail_slot(org, delivery, destination, now)
    if slot is not None:
        return _wait_for_a_slot(delivery, slot)
    limit = time_limit_s or attempt_time_limit_s(destination.type)
    return _start(org, delivery, destination, now, lease_for(limit))


def _comes_again(delivery_id: int) -> None:
    """A busy claim wrote nothing. As a paced one does, the row now says it is due now,
    its message coming again in AGAIN_IN_S, so the sweep queues no second one. A row
    another transaction holds is left to it."""
    with transaction.atomic():
        held = (
            Delivery.objects.select_for_update(no_key=True, skip_locked=True)
            .filter(pk=delivery_id, status=DeliveryStatus.PENDING)
            .values_list("pk", flat=True)
        )
        if held.first() is None:
            return
        now = database_clock()
        Delivery.objects.filter(pk=delivery_id, next_attempt_at__lt=now).update(
            next_attempt_at=now
        )


def _not_due(delivery: Delivery, now: datetime) -> Refused:
    """A message run before its time: Celery runs an ETA message a few milliseconds
    early, and a worker whose clock is ahead of the database's runs it early by that
    much. Queued again for the time left on the database's clock, at least AGAIN_IN_S
    from now, never for an absolute time the worker may already think past; a repeat
    finds it in flight, ended or not due.

    Further off than any delay after an ordinary failure, it is taken for a stray copy
    (the broker hands out again a message held for an hour, the sweep queues one that is
    late): another was queued for that time, and one lost is the sweep's. Queued again,
    every copy would live as long as the delivery waits."""
    left = delivery.next_attempt_at - now
    if left > MAX_DELAY:
        log.info(
            "delivery_not_due: %s until %s, a stray message",
            delivery.pk,
            delivery.next_attempt_at.isoformat(),
            extra=_about(delivery),
        )
        return Refused.NOT_DUE
    wait_s = max(left.total_seconds(), AGAIN_IN_S)
    log.info(
        "delivery_not_due: %s until %s",
        delivery.pk,
        delivery.next_attempt_at.isoformat(),
        extra=_about(delivery) | {"again_in_s": wait_s},
    )
    pk = delivery.pk
    on_commit(lambda: again_soon(pk, in_s=wait_s))
    return Refused.NOT_DUE


def _destination_for_share(pk: int) -> Destination:
    """FOR SHARE: a claim waits for a change or deletion of the destination to
    commit, and that change waits for the claim, so no attempt starts after it."""
    return Destination.objects.raw(
        "SELECT * FROM destinations WHERE id = %s FOR SHARE", [pk]
    )[0]


def _take_over(delivery: Delivery, lease_ended: datetime, now: datetime) -> int:
    """The worker that held the lease never recorded: its attempt is lease_lost, and
    the delivery is pending again. How many of its workers died in this cycle. After
    the first it is due at once, after each later one a doubling delay from the lease's
    end: a message that kills its worker comes round ever more slowly."""
    DeliveryAttempt.objects.filter(delivery=delivery, finished_at__isnull=True).update(
        finished_at=now, outcome=AttemptOutcome.LEASE_LOST, error="lease_lost"
    )
    delivery.status = DeliveryStatus.PENDING
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.last_error = AttemptOutcome.LEASE_LOST
    lost = DeliveryAttempt.objects.filter(
        delivery=delivery,
        number__gt=delivery.attempts - delivery.cycle_attempts,
        outcome=AttemptOutcome.LEASE_LOST,
    ).count()
    delivery.next_attempt_at = lease_ended
    if lost > 1:
        delivery.next_attempt_at += _backoff(lost - 1, _rng, MAX_LOST_DELAY)
    delivery.save(
        update_fields=[
            "status",
            "next_attempt_at",
            "lease_token",
            "lease_expires_at",
            "last_error",
        ]
    )
    log.warning(
        "delivery_lease_taken_over: %s, %s workers died",
        delivery.pk,
        lost,
        extra=_about(delivery) | {"lost": lost},
    )
    return lost


def unusable(destination: Destination) -> Reason | None:
    if destination.deleted_at is not None:
        return Reason.DESTINATION_DELETED
    if destination.status != DestinationStatus.ACTIVE:
        return Reason.DESTINATION_INACTIVE
    return None


def waiting_before(
    destination_id: int | OuterRef,
    ordering_key: str | OuterRef,
    sequence: int | OuterRef,
) -> QuerySet[Delivery]:
    """The deliveries a delivery with these values waits for: earlier in its order
    (the same destination and ordering key, by sequence) and not ended."""
    return Delivery.objects.filter(
        destination_id=destination_id,
        ordering_key=ordering_key,
        sequence__lt=sequence,
        status__in=WAITING,
    )


def waits_for_an_earlier() -> Exists:
    """`waiting_before` as a condition in a query on deliveries."""
    return Exists(
        waiting_before(
            OuterRef("destination_id"), OuterRef("ordering_key"), OuterRef("sequence")
        )
    )


def _paced(org: Organization, delivery: Delivery, now: datetime) -> bool:
    """One attempt at a time per destination, `concurrent_deliveries` per
    organization: a hanging receiver holds one process, an organization two."""
    in_flight = Delivery.objects.filter(
        status=DeliveryStatus.SENDING, lease_expires_at__gt=now
    ).exclude(pk=delivery.pk)
    if in_flight.filter(destination_id=delivery.destination_id).exists():
        return True
    return in_flight.count() >= limits_of(org).concurrent_deliveries


def _hourly_slot(org: Organization, now: datetime) -> datetime | None:
    """When the next attempt fits `deliveries_per_hour`; None when one fits now."""
    allowed = limits_of(org).deliveries_per_hour
    started = DeliveryAttempt.objects.filter(started_at__gt=now - HOUR)
    over = started.count() - allowed
    if over < 0:
        return None
    oldest = started.order_by("started_at").values_list("started_at", flat=True)
    return oldest[over] + HOUR


def _mail_slot(
    org: Organization, delivery: Delivery, destination: Destination, now: datetime
) -> datetime | None:
    """When a mail fits the mail limits; None when it fits now, or is no mail. Each
    waits for a place of its own, behind the organization's older mails, so they do
    not all wake for one. It looks again after an hour at the latest: the ones ahead
    may have ended without a mail. A read, no lock: whoever loses the last place
    between here and the send is put back (`_put_back`)."""
    if destination.type != DestinationType.EMAIL or not mail.mail_on():
        return None
    if mail.wait_for_a_slot(now, org) is None:
        return None
    ahead = Delivery.objects.filter(
        status=DeliveryStatus.PENDING,
        destination__type=DestinationType.EMAIL,
        pk__lt=delivery.pk,
    ).count()
    wait = mail.wait_for_a_slot(now, org, ahead=ahead)
    assert wait is not None  # a limit that is full has no room for a later one
    return now + min(wait, HOUR)


def _wait_for_a_slot(delivery: Delivery, slot: datetime) -> Refused:
    delivery.next_attempt_at = slot
    delivery.last_error = Reason.RATE_LIMITED
    delivery.save(update_fields=["next_attempt_at", "last_error"])
    log.info(
        "delivery_rate_limited: %s until %s",
        delivery.pk,
        slot.isoformat(),
        extra=_about(delivery),
    )
    _queue_after_commit([delivery.pk], at=slot)
    return Refused.NOT_DUE


def _start(
    org: Organization,
    delivery: Delivery,
    destination: Destination,
    now: datetime,
    lease: timedelta,
) -> Claimed:
    token = uuid.uuid4()
    # Still conditional: the row lock makes it the only writer, and the condition
    # states what a claim may take.
    taken = Delivery.objects.filter(
        pk=delivery.pk, status=DeliveryStatus.PENDING
    ).update(
        status=DeliveryStatus.SENDING,
        lease_token=token,
        lease_expires_at=now + lease,
        attempts=delivery.attempts + 1,
        cycle_attempts=delivery.cycle_attempts + 1,
        cycle_started_at=delivery.cycle_started_at or now,
    )
    assert taken == 1
    delivery.refresh_from_db()
    number = delivery.attempts
    DeliveryAttempt.objects.create(
        delivery=delivery,
        number=number,
        started_at=now,
        target_shown=shown_target(destination),
    )
    log.info(
        "delivery_claimed: %s attempt %s",
        delivery.pk,
        number,
        extra=_about(delivery) | {"attempt": number},
    )
    return Claimed(
        delivery=delivery,
        destination=destination,
        notification=delivery.notification,
        token=token,
        number=number,
        now=now,
        thread_of=_first_of_its_order(delivery),
        organization=org,
    )


def shown_target(destination: Destination) -> str:
    """Where an attempt went, as the strategy may show it."""
    shown = STRATEGIES[destination.type].shown(destination.config)
    return shown.get("url") or shown.get("to", "")


def _first_of_its_order(delivery: Delivery) -> uuid.UUID | None:
    first: uuid.UUID | None = (
        Delivery.objects.filter(
            destination_id=delivery.destination_id,
            ordering_key=delivery.ordering_key,
            sequence__lt=delivery.sequence,
        )
        .order_by("sequence")
        .values_list("public_id", flat=True)
        .first()
    )
    return first


# --- the attempt ----------------------------------------------------------------


def attempt(claimed: Claimed) -> tuple[Outcome, int] | None:
    """One try, outside any transaction: no row lock waits on a receiver. Returns the
    outcome and how long it took, in milliseconds; None when the claim no longer
    holds right before the request, which then is not made (`_end_unsent`)."""
    started = time.perf_counter()
    outcome = _send(claimed)
    if outcome is None:
        return None
    return outcome, round((time.perf_counter() - started) * 1000)


def _send(claimed: Claimed) -> Outcome | None:
    destination = claimed.destination
    credentials = opened_credentials(destination)
    if isinstance(credentials, Outcome):
        return credentials
    try:
        message = messages.render(claimed.notification, claimed.now)
    except Exception as exc:
        return _send_failed(claimed, exc)
    try:
        holds = still_holds(claimed)
    except OperationalError as exc:
        return _send_failed(claimed, exc)
    if not holds:
        _end_unsent(claimed)
        return None
    try:
        return send_with(
            destination,
            credentials,
            message,
            DeliveryRef(
                delivery_id=claimed.delivery.public_id,
                event_id=claimed.notification.public_id,
                event=claimed.notification.kind,
                occurred_at=claimed.notification.occurred_at,
                attempt=claimed.number,
                now=claimed.now,
                thread_of=claimed.thread_of,
                organization=claimed.organization,
            ),
        )
    except Exception as exc:
        return _send_failed(claimed, exc)


def still_holds(claimed: Claimed) -> bool:
    """Read right before the request: the delivery is still this attempt's, under a
    lease the database's clock has not passed, its notification not stripped by a
    purge and its destination neither deleted nor switched off. A worker that pauses
    after this read can still send once (docs/adr/0054, 0059)."""
    return Delivery.objects.filter(
        pk=claimed.delivery.pk,
        status=DeliveryStatus.SENDING,
        lease_token=claimed.token,
        lease_expires_at__gt=database_clock(),
        notification__content_purged_at__isnull=True,
        destination__deleted_at__isnull=True,
        destination__status=DestinationStatus.ACTIVE,
    ).exists()


def _end_unsent(claimed: Claimed) -> None:
    """No request was made. A delivery still this attempt's whose destination was
    deleted or switched off ends skipped, and the attempt is not counted. Any other is
    left as it is, for the claim that comes once the lease has passed."""
    with transaction.atomic():
        gone = unusable(_destination_for_share(claimed.destination.pk))
        delivery = _still_sending(claimed)
        if delivery is not None and gone is not None:
            _uncount(delivery, claimed.number)
            _end(delivery, DeliveryStatus.SKIPPED, gone)
            return
    log.info(
        "delivery_not_sent_claim_lost: %s attempt %s",
        claimed.delivery.pk,
        claimed.number,
        extra=_about(claimed.delivery) | {"attempt": claimed.number},
    )


def _uncount(delivery: Delivery, number: int) -> None:
    """Nothing was tried: the attempt leaves no trace in the counts or the window."""
    DeliveryAttempt.objects.filter(delivery=delivery, number=number).delete()
    delivery.attempts -= 1
    delivery.cycle_attempts -= 1
    if delivery.cycle_attempts == 0:
        delivery.cycle_started_at = None
    delivery.save(update_fields=["attempts", "cycle_attempts", "cycle_started_at"])


def _still_sending(claimed: Claimed) -> Delivery | None:
    """The delivery, locked, while it is under this attempt's lease token."""
    return (
        Delivery.objects.select_for_update(no_key=True)
        .filter(
            pk=claimed.delivery.pk,
            status=DeliveryStatus.SENDING,
            lease_token=claimed.token,
        )
        .first()
    )


def _send_failed(claimed: Claimed, exc: Exception) -> Outcome:
    # The type only: the message of an exception from a sender can hold the URL.
    log.error(
        "delivery_send_failed: %s %s",
        claimed.delivery.pk,
        type(exc).__name__,
        extra=_about(claimed.delivery),
    )
    return DATABASE_LOST if isinstance(exc, OperationalError) else SEND_FAILED


SEND_FAILED = Outcome(
    AttemptOutcome.ERROR,
    final=True,
    reason=Reason.SEND_FAILED,
    error=SendError.SEND_FAILED,
)
# Postgres went away under the attempt: no bug, and nothing the receiver said.
DATABASE_LOST = Outcome(
    AttemptOutcome.ERROR, error=SendError.SEND_FAILED, never_last=True
)


def opened_credentials(destination: Destination) -> dict[str, Any] | None | Outcome:
    """The destination's credentials, or the final outcome when no configured key
    opens them. A delivery and a ping both open them first."""
    try:
        return destination_secrets.credentials_of(destination)
    except CannotDecrypt:
        return Outcome(
            AttemptOutcome.ERROR,
            final=True,
            reason=Reason.CANNOT_DECRYPT,
            error=SendError.CANNOT_DECRYPT,
        )


def send_with(
    destination: Destination,
    credentials: dict[str, Any] | None,
    message: Message,
    ref: DeliveryRef,
) -> Outcome:
    """One message through the destination's type, as a delivery and a ping send it.
    Raises only for a bug in sending, which the caller logs by its type and counts as
    SEND_FAILED."""
    return STRATEGIES[destination.type].send(
        destination,
        credentials,
        message,
        ref,
        timeout=settings.PULSE_DELIVERY_TIMEOUT_S,
    )


# --- recording ------------------------------------------------------------------


def record(
    claimed: Claimed, outcome: Outcome, duration_ms: int
) -> DeliveryStatus | None:
    """Write the attempt's result and the delivery's next state, only while the lease
    is still this attempt's. None when it was taken over meanwhile, or a commit whose
    answer was lost had written it: nothing changes."""
    return again_if_lost(
        connection, lambda: _record(claimed, outcome, duration_ms), RECORD_AGAIN_S
    )


def _record(
    claimed: Claimed, outcome: Outcome, duration_ms: int
) -> DeliveryStatus | None:
    with transaction.atomic():
        destination = destination_for_update(claimed.destination.pk)
        log_if_signed_with_destroyed(
            claimed.destination,
            destination,
            _about(claimed.delivery) | {"attempt": claimed.number},
        )
        delivery = _still_sending(claimed)
        now = database_clock()
        if delivery is not None and outcome.held_back is not None:
            _put_back(delivery, destination, claimed.number, now + outcome.held_back)
            return DeliveryStatus(delivery.status)
        if delivery is None or not _finish_attempt(claimed, outcome, duration_ms, now):
            log.info(
                "delivery_late_result_ignored: %s attempt %s",
                claimed.delivery.pk,
                claimed.number,
                extra=_about(claimed.delivery) | {"attempt": claimed.number},
            )
            return None
        observed(destination.pk, outcome, now)
        delivery.last_status_code = outcome.status_code
        delivery.last_error = outcome.error
        _next_state(delivery, destination, outcome, now)
        return DeliveryStatus(delivery.status)


def _put_back(
    delivery: Delivery, destination: Destination, number: int, at: datetime
) -> None:
    """Pulse's own mail limits had no room after all: the delivery waits as one refused
    by its claim does, or is skipped when its destination went meanwhile."""
    _uncount(delivery, number)
    gone = unusable(destination)
    if gone is not None:
        _end(delivery, DeliveryStatus.SKIPPED, gone)
        return
    delivery.status = DeliveryStatus.PENDING
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.save(update_fields=["status", "lease_token", "lease_expires_at"])
    _wait_for_a_slot(delivery, at)


def log_if_signed_with_destroyed(
    used: Destination, current: Destination, about: dict[str, Any]
) -> None:
    """An attempt or a ping in flight while a rotation destroyed its secret: it may
    have reached the receiver after the rotation (docs/adr/0068)."""
    if destination_secrets.signed_with_destroyed(used, current):
        log.warning(
            "signed_with_destroyed_secret: destination %s",
            current.pk,
            extra=about | {"destination_id": current.pk},
        )


def destination_for_update(pk: int) -> Destination:
    """FOR NO KEY UPDATE, since its health is written: two writers of one destination
    queue instead of both holding FOR SHARE and each waiting for the other's."""
    return Destination.objects.raw(
        "SELECT * FROM destinations WHERE id = %s FOR NO KEY UPDATE", [pk]
    )[0]


def observed(destination_id: int, outcome: Outcome, now: datetime) -> None:
    """The destination's health after an attempt or a ping seen at `now`, under its
    row lock. An outcome older than the one stored changes nothing; `health_since`
    moves only when the state changes. The reason is a code: the final Reason, else
    the attempt's error."""
    state = Observed.OK if outcome.result == AttemptOutcome.SENT else Observed.FAILED
    reason = "" if state == Observed.OK else (outcome.reason or outcome.error)
    Destination.objects.filter(
        Q(last_outcome_at__isnull=True) | Q(last_outcome_at__lte=now),
        pk=destination_id,
    ).update(
        last_outcome=state,
        last_outcome_at=now,
        last_outcome_reason=reason[:64],
        health_since=Case(
            When(last_outcome=state, then=F("health_since")), default=Value(now)
        ),
    )


def _finish_attempt(
    claimed: Claimed, outcome: Outcome, duration_ms: int, now: datetime
) -> bool:
    """Written once: False when a takeover already wrote it lease_lost."""
    return bool(
        DeliveryAttempt.objects.filter(
            delivery_id=claimed.delivery.pk,
            number=claimed.number,
            finished_at__isnull=True,
        ).update(
            finished_at=now,
            outcome=outcome.result,
            status_code=outcome.status_code,
            duration_ms=duration_ms,
            error=outcome.error,
        )
    )


def _next_state(
    delivery: Delivery, destination: Destination, outcome: Outcome, now: datetime
) -> None:
    if outcome.result == AttemptOutcome.SENT:
        delivery.sent_at = now
        _end(delivery, DeliveryStatus.SENT, None)
        return
    if outcome.final:
        assert outcome.reason is not None
        _end(delivery, DeliveryStatus.FAILED, outcome.reason)
        return
    gone = unusable(destination)
    if gone is not None:
        _end(delivery, DeliveryStatus.SKIPPED, gone)
        return
    assert delivery.cycle_started_at is not None
    window_end = delivery.cycle_started_at + window()
    if now >= window_end and not outcome.never_last:
        reason = (
            Reason.RECEIVER_AUTH_REFUSED
            if outcome.status_code in AUTH_REFUSALS
            else Reason.RETRY_WINDOW_ENDED
        )
        _end(delivery, DeliveryStatus.FAILED, reason)
        return
    if now >= window_end:
        window_end = now + MAX_DELAY
    due = next_attempt_at(delivery.cycle_attempts, now, window_end, outcome.retry_after)
    delivery.status = DeliveryStatus.PENDING
    delivery.next_attempt_at = due
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.save(
        update_fields=[
            "status",
            "next_attempt_at",
            "lease_token",
            "lease_expires_at",
            "last_status_code",
            "last_error",
        ]
    )
    _retry_when_due(delivery)


def _retry_when_due(delivery: Delivery) -> None:
    log.info(
        "delivery_retry: %s next at %s",
        delivery.pk,
        delivery.next_attempt_at.isoformat(),
        extra=_about(delivery) | {"error": delivery.last_error},
    )
    _queue_after_commit([delivery.pk], at=delivery.next_attempt_at)


def _backoff(
    failures: int, rng: random.Random, longest: timedelta = MAX_DELAY
) -> timedelta:
    """After the n-th failure: a delay doubling from FIRST_DELAY to `longest`, drawn
    between half and all of it (equal jitter)."""
    ceiling = FIRST_DELAY * min(2 ** (failures - 1), longest / FIRST_DELAY)
    return timedelta(
        seconds=rng.uniform(ceiling.total_seconds() / 2, ceiling.total_seconds())
    )


def next_attempt_at(
    cycle_attempts: int,
    now: datetime,
    window_end: datetime,
    retry_after: timedelta | None,
    rng: random.Random = _rng,
) -> datetime:
    """After the n-th attempt of a cycle: its backoff, never past the window's end, so
    the last attempt falls on it. A longer Retry-After is waited for, up to
    MAX_RETRY_AFTER, past the window's end too: once, since the next failure then ends
    the delivery."""
    delay = _backoff(cycle_attempts, rng)
    if retry_after is not None and retry_after > delay:
        return now + min(retry_after, MAX_RETRY_AFTER)
    return min(now + delay, window_end)


# --- ending, order and queueing --------------------------------------------------


def _end(
    delivery: Delivery,
    status: DeliveryStatus,
    reason: Reason | None,
) -> Refused:
    """Every way a delivery ends: the lease goes, and the deliveries waiting behind it
    in its order are queued."""
    delivery.status = status
    delivery.reason = reason or ""
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.save(
        update_fields=[
            "status",
            "reason",
            "sent_at",
            "lease_token",
            "lease_expires_at",
            "last_status_code",
            "last_error",
        ]
    )
    about = _about(delivery) | {"reason": delivery.reason}
    if status == DeliveryStatus.SENT:
        log.info("delivery_sent: %s", delivery.pk, extra=about)
    else:
        log.warning(
            "delivery_%s: %s, %s", status, delivery.pk, delivery.reason, extra=about
        )
        if delivery.attempts == 0 and reason not in (None, Reason.MONITOR_DELETED):
            _warn_if_nobody_was_told(
                Notification.objects.filter(pk=delivery.notification_id), reason
            )
    _queue_after_commit(_followers(delivery))
    return Refused.ENDED


def _followers(delivery: Delivery) -> list[int]:
    return list(
        Delivery.objects.filter(
            destination_id=delivery.destination_id,
            ordering_key=delivery.ordering_key,
            sequence__gt=delivery.sequence,
            status=DeliveryStatus.PENDING,
        ).values_list("pk", flat=True)
    )


def _queue_after_commit(ids: Iterable[int], *, at: datetime | None = None) -> None:
    ids = list(ids)
    if ids:
        on_commit(lambda: queue(ids, at=at))


def queue(ids: Iterable[int], *, at: datetime | None = None) -> int:
    """Queue each delivery now, or for `at`. The first failed publish ends the batch,
    in one line: the rows stay pending, and the sweep queues them (docs/adr/0062).
    How many were queued."""
    from .tasks import send_delivery  # tasks imports this module: bind at call time

    ids = list(ids)
    limits = _time_limits(ids)
    for n, pk in enumerate(ids):
        try:
            if at is None:
                send_delivery.apply_async(args=(pk,), time_limit=limits[pk])
            else:
                send_delivery.apply_async(args=(pk,), eta=at, time_limit=limits[pk])
        except Exception:
            not_queued = ids[n:]
            log.warning(
                "delivery_publish_failed: %s, %s not queued",
                pk,
                len(not_queued),
                exc_info=True,
                extra={
                    "delivery": pk,
                    "not_queued": len(not_queued),
                    "not_queued_ids": not_queued[:50],
                },
            )
            return n
    return len(ids)


def _time_limits(ids: list[int]) -> dict[int, int]:
    """Each message carries its attempt's hard limit, by the destination's type; the
    longest, a mail's, when the row cannot be read."""
    kinds: dict[int, str] = {}
    try:
        kinds = dict(
            Delivery.objects.filter(pk__in=ids).values_list("pk", "destination__type")
        )
    except DatabaseError:
        log.warning("delivery_type_unread: %s", ids, exc_info=True)
    return {pk: attempt_time_limit_s(kinds.get(pk, "email")) for pk in ids}


def again_soon(delivery_id: int, *, in_s: float = AGAIN_IN_S) -> None:
    """A claim refused for pacing or a busy lock, or run before its time: tried again
    in `in_s`, a countdown on the clock of the worker that runs it."""
    from .tasks import send_delivery

    try:
        send_delivery.apply_async(
            args=(delivery_id,),
            countdown=in_s,
            time_limit=_time_limits([delivery_id])[delivery_id],
        )
    except Exception:
        log.warning(
            "delivery_publish_failed: %s",
            delivery_id,
            exc_info=True,
            extra={"delivery": delivery_id},
        )


# --- destinations and their open incidents ---------------------------------------


def open_count(destination: Destination) -> int:
    """The incidents (ordering keys) this destination was told of and not yet told
    the end of: what a change of its address or its deletion would cut off."""
    closed = Notification.objects.filter(
        closes=True, ordering_key=OuterRef("ordering_key")
    )
    return (
        Delivery.objects.filter(destination=destination, notification__closes=False)
        .filter(counted())
        .exclude(Exists(closed))
        .values("ordering_key")
        .distinct()
        .count()
    )


def skip_pending(deliveries: QuerySet[Delivery], reason: Reason) -> list[int]:
    """Called with the destination (or what the deliveries belong to) locked: every
    pending one ends skipped. One being sent is left to its worker, which sends it
    only if its destination is still there and switched on right before the request."""
    skipped = list(
        deliveries.select_for_update(no_key=True)
        .filter(status=DeliveryStatus.PENDING)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if skipped:
        Delivery.objects.filter(pk__in=skipped).update(
            status=DeliveryStatus.SKIPPED, reason=reason
        )
        if reason != Reason.MONITOR_DELETED:
            _warn_if_nobody_was_told(
                Notification.objects.filter(deliveries__in=skipped), reason
            )
    return skipped


def _warn_if_nobody_was_told(ended: QuerySet[Notification], reason: Reason) -> None:
    """Called once a delivery of each ended untried: an opening none of whose
    deliveries was tried or still waits. Its row is locked first, so of two that end
    at once the later sees the other's end, and it is said once."""
    openings = list(
        Notification.objects.select_for_update(no_key=True)
        .filter(pk__in=ended.values("pk"), closes=False)
        .order_by("pk")
    )
    told = set(
        Delivery.objects.filter(counted(), notification__in=openings).values_list(
            "notification_id", flat=True
        )
    )
    for opening in openings:
        if opening.pk not in told:
            _warn_reached_nobody(opening, reason)


def _warn_reached_nobody(opening: Notification, reason: Reason) -> None:
    on_commit(
        lambda: log.warning(
            "notification_reached_nobody: %s (%s), %s",
            opening.pk,
            opening.kind,
            reason,
            extra={
                "notification": opening.pk,
                "event_id": str(opening.public_id),
                "kind": opening.kind,
                "ordering_key": opening.ordering_key,
                "group_key": opening.group_key,
                "reason": str(reason),
            },
        )
    )


def skip_left_by_deletion() -> list[int]:
    """Called by an organization's restore, in its schema, with its row locked:
    every delivery still waiting ends skipped, organization_was_deleted
    (docs/adr/0061)."""
    return end_unfinished(Delivery.objects.all(), Reason.ORGANIZATION_WAS_DELETED)


def left_by_deletion() -> int:
    """How many deliveries a restore now would skip, in the organization's schema."""
    return _unfinished(Delivery.objects.all(), database_clock()).count()


def _unfinished(deliveries: QuerySet[Delivery], now: datetime) -> QuerySet[Delivery]:
    """Each pending one, and each sending one whose lease has passed."""
    return deliveries.filter(
        Q(status=DeliveryStatus.PENDING)
        | Q(status=DeliveryStatus.SENDING, lease_expires_at__lte=now)
    )


def end_unfinished(deliveries: QuerySet[Delivery], reason: Reason) -> list[int]:
    """Called with what the deliveries belong to locked: each pending one, and each
    sending one whose lease has passed (its worker died; its attempt ends
    lease_lost), ends skipped with `reason`, in id order. One whose lease still holds
    is left: it finishes and is recorded. The ids ended."""
    now = database_clock()
    waiting = list(
        _unfinished(deliveries, now)
        .select_for_update(no_key=True)
        .order_by("pk")
        .values_list("pk", "status")
    )
    abandoned = [pk for pk, status in waiting if status == DeliveryStatus.SENDING]
    DeliveryAttempt.objects.filter(
        delivery_id__in=abandoned, finished_at__isnull=True
    ).update(finished_at=now, outcome=AttemptOutcome.LEASE_LOST, error="lease_lost")
    Delivery.objects.filter(pk__in=abandoned).update(
        last_error=AttemptOutcome.LEASE_LOST
    )
    ended = [pk for pk, _ in waiting]
    Delivery.objects.filter(pk__in=ended).update(
        status=DeliveryStatus.SKIPPED,
        reason=reason,
        lease_token=None,
        lease_expires_at=None,
    )
    return ended


def _about(delivery: Delivery) -> dict[str, Any]:
    """What a log line says of a delivery: ids, never a URL, an address or a body."""
    return {
        "delivery": delivery.pk,
        "delivery_id": str(delivery.public_id),
        "notification": delivery.notification_id,
        "destination": delivery.destination_id,
        "status": delivery.status,
    }


def outcome_logged(claimed: Claimed, outcome: Outcome) -> None:
    log.info(
        "delivery_attempt: %s attempt %s %s",
        claimed.delivery.pk,
        claimed.number,
        outcome.result,
        extra=_about(claimed.delivery)
        | {
            "attempt": claimed.number,
            "type": claimed.destination.type,
            "outcome": outcome.result,
            "status_code": outcome.status_code,
            "error": outcome.error,
        },
    )


# --- a manual retry ---------------------------------------------------------------

RETRYABLE = (DeliveryStatus.FAILED, DeliveryStatus.EXPIRED)


@dataclass(frozen=True)
class ItsOrder:
    """A delivery, its destination, the deliveries after it in its order (the same
    destination and ordering key, by sequence), and whether a purge stripped its
    notification."""

    delivery: Delivery
    destination: Destination
    later: list[Delivery]
    content_purged: bool


def its_order(pk: int, *, locked: bool) -> ItsOrder | None:
    """Read as it is now, or locked in the claim's order: the destination FOR SHARE,
    then every delivery of its order FOR NO KEY UPDATE in id order. The notification
    is read after the locks, by a statement of its own: a purge that held them has
    committed by then, and a row joined to the locked ones could be its old version."""
    key = (
        Delivery.objects.filter(pk=pk)
        .values_list("destination_id", "ordering_key")
        .first()
    )
    if key is None:
        return None
    destination_id, ordering_key = key
    rows = Delivery.objects.filter(
        destination_id=destination_id, ordering_key=ordering_key
    ).order_by("pk")
    if locked:
        destination = _destination_for_share(destination_id)
        rows = rows.select_for_update(no_key=True)
    else:
        destination = Destination.objects.get(pk=destination_id)
    order = list(rows)
    delivery = next(row for row in order if row.pk == pk)
    return ItsOrder(
        delivery=delivery,
        destination=destination,
        later=sorted(
            (row for row in order if row.sequence > delivery.sequence),
            key=lambda row: row.sequence,
        ),
        content_purged=Notification.objects.filter(
            pk=delivery.notification_id, content_purged_at__isnull=False
        ).exists(),
    )


def rearm(delivery: Delivery) -> None:
    """A new cycle, under the delivery's lock: pending, due now and aged from now,
    with this cycle's count and its last result cleared. Its attempts, their rows,
    its id sent as `webhook-id`, and its notification stay."""
    now = database_clock()
    rearmed = Delivery.objects.filter(pk=delivery.pk, status__in=RETRYABLE).update(
        status=DeliveryStatus.PENDING,
        reason="",
        last_error="",
        last_status_code=None,
        cycle_attempts=0,
        cycle_started_at=None,
        next_attempt_at=now,
        age_from=now,
    )
    assert rearmed == 1


@dataclass(frozen=True)
class Ending:
    """What a retry of an earlier delivery did to its order's ending: the deliveries
    re-armed (as they were before) and the one made."""

    rearmed: list[Delivery]
    made: Delivery | None


def bring_the_ending(order: ItsOrder) -> Ending:
    """Whoever is sent an incident's opening again is sent its ending after it: a
    failed or expired one is re-armed; when the incident ended and this destination
    was owed nothing then (its opening never tried), the ending's delivery is made.
    A skipped one stays skipped. It waits behind the opening, queued when the opening
    ends (`_end`)."""
    rearmed = [row for row in order.later if row.status in RETRYABLE]
    for row in rearmed:
        rearm(row)
    return Ending(rearmed, None if order.later else _owed_ending(order.delivery))


def _owed_ending(delivery: Delivery) -> Delivery | None:
    ending = (
        Notification.objects.filter(
            ordering_key=delivery.ordering_key,
            closes=True,
            sequence__gt=delivery.sequence,
        )
        .order_by("sequence")
        .first()
    )
    if ending is None:
        return None
    now = database_clock()
    try:
        with transaction.atomic():
            return Delivery.objects.create(
                notification=ending,
                destination_id=delivery.destination_id,
                ordering_key=ending.ordering_key,
                sequence=ending.sequence,
                next_attempt_at=now,
                age_from=now,
            )
    except IntegrityError as exc:
        if violated_constraint(exc) != "uq_delivery_notification_destination":
            raise
    return None
