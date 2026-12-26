"""Testing a destination: one message through its type's own sending, made by the
worker, its result written on the destination with its health. No notification,
delivery or attempt row; the ping's id is logged, never stored (docs/adr/0063).

Asked for by an owner or admin a few times an hour per destination, and once, not
counted, when the destination is made."""

import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime

from django.db import transaction

from core import ratelimit
from core.db import database_clock
from core.errors import TooManyAttemptsError
from core.mail import one_line
from orgs import lookup, policy
from orgs.limits import limits_of
from orgs.models import Organization
from orgs.policy import Action, Actor
from orgs.tenancy import current_schema, on_commit

from . import deliveries
from .errors import DestinationInactive
from .messages import Message
from .models import Destination, DestinationStatus, Reason
from .router import router
from .strategies import DeliveryRef, Outcome

log = logging.getLogger(__name__)

MINUTE_S = 60
HOUR_S = 3600
counts_clock: Callable[[], float] = time.time


def request_ping(actor: Actor, destination: Destination) -> uuid.UUID:
    """Queue a ping of a live, active destination after the commit; its id. Counted
    per destination, a minute's first, then the hour's."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    if destination.status != DestinationStatus.ACTIVE:
        raise DestinationInactive(destination.pk)
    _count(destination)
    return _queue(destination, actor)


def queue_ping(destination: Destination, actor: Actor) -> uuid.UUID:
    """The ping a new destination gets after its creation commits, not counted."""
    return _queue(destination, actor)


def _count(destination: Destination) -> None:
    org = lookup.serving(current_schema())
    assert org is not None, "a request is served in its organization"
    limits = limits_of(org)
    key = f"destination-ping:{current_schema()}:{destination.pk}"
    now = counts_clock()
    with ratelimit.fail_closed():
        for limit, value, window_s in (
            (
                "destination_pings_per_minute",
                limits.destination_pings_per_minute,
                MINUTE_S,
            ),
            ("destination_pings_per_hour", limits.destination_pings_per_hour, HOUR_S),
        ):
            decision = ratelimit.fixed_window(
                f"{key}:{window_s}", value, now, window_s=window_s
            )
            if not decision.allowed:
                raise TooManyAttemptsError(decision.retry_after, limit=limit)


def _queue(destination: Destination, actor: Actor) -> uuid.UUID:
    ping_id = uuid.uuid4()
    pk, type_ = destination.pk, destination.type
    log.info(
        "destination_ping_requested: destination %s ping %s",
        pk,
        ping_id,
        extra={
            "destination_id": pk,
            "ping_id": str(ping_id),
            "membership_id": actor.membership_id,
            "key_id": actor.key_id,
        },
    )
    on_commit(lambda: _publish(pk, type_, ping_id))
    return ping_id


def _publish(destination_id: int, type_: str, ping_id: uuid.UUID) -> None:
    """A lost message loses the ping only: nothing records it, and the answer
    already said 202."""
    from .tasks import ping_destination  # tasks imports this module

    try:
        ping_destination.apply_async(
            args=(destination_id, str(ping_id)),
            time_limit=deliveries.attempt_time_limit_s(type_),
        )
    except Exception as exc:
        log.error(
            "destination_ping_publish_failed: destination %s %s",
            destination_id,
            type(exc).__name__,
            extra={"destination_id": destination_id, "ping_id": str(ping_id)},
        )


# --- in the worker -------------------------------------------------------------------


def run_ping(org: Organization, destination_id: int, ping_id: uuid.UUID) -> None:
    """One attempt to a destination still live and active, then its result written.
    Only the outcome's codes are logged, never where it went."""
    destination = Destination.objects.filter(pk=destination_id).first()
    if destination is None or deliveries.unusable(destination) is not None:
        log.info(
            "destination_ping_skipped: destination %s ping %s",
            destination_id,
            ping_id,
            extra={"destination_id": destination_id, "ping_id": str(ping_id)},
        )
        return
    started = time.perf_counter()
    outcome = _sent(org, destination, ping_id)
    duration_ms = round((time.perf_counter() - started) * 1000)
    written(destination_id, outcome, duration_ms)
    log.info(
        "destination_ping: destination %s %s",
        destination_id,
        outcome.result,
        extra={
            "destination_id": destination_id,
            "ping_id": str(ping_id),
            "type": destination.type,
            "outcome": str(outcome.result),
            "status_code": outcome.status_code,
            "error": outcome.reason or outcome.error,
        },
    )


def _sent(org: Organization, destination: Destination, ping_id: uuid.UUID) -> Outcome:
    credentials = deliveries.opened_credentials(destination)
    if isinstance(credentials, Outcome):
        return credentials
    try:
        return deliveries.send_with(
            destination,
            credentials,
            message_for(
                destination, org, ping_id, database_clock(), _routed(destination)
            ),
            DeliveryRef(ping_id, None, org),
        )
    except Exception as exc:
        log.error(
            "destination_ping_send_failed: destination %s %s",
            destination.pk,
            type(exc).__name__,
            extra={"destination_id": destination.pk, "ping_id": str(ping_id)},
        )
        return deliveries.SEND_FAILED


def written(destination_id: int, outcome: Outcome, duration_ms: int) -> None:
    """The ping's result and the health it shows, under the destination's lock, at
    the database's time once the lock is held."""
    with transaction.atomic():
        deliveries.destination_for_update(destination_id)
        now = database_clock()
        Destination.objects.filter(pk=destination_id).update(
            last_ping_at=now,
            last_ping_status_code=outcome.status_code,
            last_ping_ms=duration_ms,
            last_ping_error=error_code(outcome),
        )
        deliveries.observed(destination_id, outcome, now)


def error_code(outcome: Outcome) -> str:
    """A code or a status: a relay's reply can name the mailbox, so a mail refused
    for good keeps its reply code only."""
    if outcome.reason == Reason.EMAIL_REJECTED:
        return str(outcome.status_code)
    return outcome.error


def _routed(destination: Destination) -> bool:
    return router().destinations_routed().filter(destination=destination).exists()


def message_for(
    destination: Destination,
    org: Organization,
    ping_id: uuid.UUID,
    now: datetime,
    routed: bool,
) -> Message:
    """What each type receives: a webhook a signed body of its own event, Slack and
    mail a line naming the destination. Each says when no route sends the destination
    alerts: a test that arrives would otherwise read as "alerts arrive"."""
    line = f"Pulse test for destination {destination.name}"
    arrives = "If you read this, mail from Pulse reaches this address."
    if routed:
        arrives += (
            f" It gets the alerts that the routes of {org.slug} send it. Nothing "
            "needs to be done."
        )
    else:
        line += (
            ". It gets no alert yet: no enabled route names it. An owner or admin adds one "
            f'with POST /t/{org.slug}/routes/ and "destination_id": {destination.pk}.'
        )
    return Message(
        body={
            "version": 1,
            "event": "ping",
            "delivery_id": str(ping_id),
            "organization_id": str(org.public_id),
            "organization": org.slug,
            "destination_id": destination.pk,
            "routed": routed,
            "sent_at": now.isoformat(),
        },
        line=one_line(line),
        subject=one_line(f"[Pulse] test for destination {destination.name}"),
        text=f"{one_line(line).removesuffix('.')}.\n\n{arrives}",
    )


def accepted(destination: Destination) -> bool:
    """Whether its last ping was taken: an accepted attempt has no error."""
    return destination.last_ping_at is not None and destination.last_ping_error == ""
