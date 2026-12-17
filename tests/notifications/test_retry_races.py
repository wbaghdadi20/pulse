"""A manual retry racing another retry, the claim of the delivery after it, a
destination switched off, and a purge, on two real connections: the first holds its
transaction open until the second waits on one of its locks, then commits. The rows
are committed for the other connection to see them: `committed` empties acme's
tables afterwards."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from core.db import database_clock
from core.errors import ConflictError
from notifications import deliveries, history, resend, services, tasks
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    DestinationStatus,
    Notification,
    Reason,
)
from tests.conftest import create_destination
from tests.notifications import conftest as delivering
from tests.notifications import test_delivery_races as races
from tests.teams.test_team_delete_race import while_the_first_holds

receiver = delivering.receiver
actor = races.actor
inside = races.inside

HOST = "hooks.example.com"
ACCEPTED = "accepted"


def answer_of(work: Callable[[], Any]) -> Callable[[], str]:
    """`work` as the code it was refused with, or ACCEPTED."""

    def run() -> str:
        try:
            work()
        except ConflictError as exc:
            assert exc.code is not None
            return exc.code
        return ACCEPTED

    return run


def ended(delivery: Delivery, status: DeliveryStatus, reason: Reason) -> Delivery:
    Delivery.objects.filter(pk=delivery.pk).update(
        status=status, reason=reason, attempts=1, cycle_attempts=1
    )
    delivery.refresh_from_db()
    return delivery


def incident(destination, key: str = "incident:1") -> tuple[Delivery, Notification]:
    """An opening, failed, and its ending notified to the destination it was told."""
    opening = services.notify(
        kind="report.opened",
        payload={"line": "opened"},
        destination_ids=[destination.pk],
        dedup_key=f"{key}:opened",
        occurred_at=datetime.now(UTC),
        ordering_key=key,
        sequence=1,
        closes=False,
    ).deliveries.get()
    ended(opening, DeliveryStatus.FAILED, Reason.RECEIVER_REFUSED)
    ending = services.notify_ending(
        kind="report.resolved",
        payload={"line": "resolved"},
        dedup_key=f"{key}:resolved",
        ordering_key=key,
        sequence=2,
        occurred_at=datetime.now(UTC),
    )
    return opening, ending


def failed_delivery(destination) -> Delivery:
    delivery = services.notify(
        kind="report.ready",
        payload={"line": "ready"},
        destination_ids=[destination.pk],
        dedup_key="report:1",
        occurred_at=datetime.now(UTC),
    ).deliveries.get()
    return ended(delivery, DeliveryStatus.FAILED, Reason.RECEIVER_REFUSED)


def test_two_retries_of_one_delivery_one_is_accepted(committed, actor, published):
    delivery = failed_delivery(create_destination())

    second = while_the_first_holds(
        lambda: resend.retry_delivery(actor, delivery.pk),
        inside(committed, answer_of(lambda: resend.retry_delivery(actor, delivery.pk))),
    )

    assert second == "in_progress"
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.PENDING


def test_a_retry_of_an_opening_while_its_ending_is_claimed_is_superseded(
    committed, actor, published
):
    destination = create_destination()
    opening, ending = incident(destination)
    ending_delivery = ending.deliveries.get()

    second = while_the_first_holds(
        lambda: deliveries.claim(committed, ending_delivery.pk),
        inside(committed, answer_of(lambda: resend.retry_delivery(actor, opening.pk))),
    )

    assert second == "superseded"
    opening.refresh_from_db()
    assert opening.status == DeliveryStatus.FAILED


def test_an_ending_claimed_while_its_opening_is_retried_waits_and_follows_it(
    committed, actor, published, receiver
):
    destination = create_destination()
    opening, ending = incident(destination)
    ending_delivery = ending.deliveries.get()

    second = while_the_first_holds(
        lambda: resend.retry_delivery(actor, opening.pk),
        inside(committed, lambda: deliveries.claim(committed, ending_delivery.pk)),
    )

    assert second == deliveries.Refused.WAIT_ORDER
    tasks.send_delivery(opening.pk)
    tasks.send_delivery(ending_delivery.pk)
    assert [r.headers["webhook-id"] for r in receiver.to(HOST)] == [
        str(opening.public_id),
        str(ending_delivery.public_id),
    ]


def test_a_retry_while_the_destination_is_switched_off_is_refused(
    committed, actor, published
):
    destination = create_destination()
    delivery = failed_delivery(destination)

    def switch_off() -> None:
        services.change_destination(
            actor,
            destination.pk,
            {"status": DestinationStatus.INACTIVE},
            recent_password=True,
            confirm=True,
        )

    second = while_the_first_holds(
        switch_off,
        inside(committed, answer_of(lambda: resend.retry_delivery(actor, delivery.pk))),
    )

    assert second == "destination_inactive"


def test_a_destination_switched_off_while_a_retry_holds_skips_the_retried_delivery(
    committed, actor, published, receiver
):
    destination = create_destination()
    delivery = failed_delivery(destination)

    def switch_off() -> None:
        services.change_destination(
            actor,
            destination.pk,
            {"status": DestinationStatus.INACTIVE},
            recent_password=True,
            confirm=True,
        )

    while_the_first_holds(
        lambda: resend.retry_delivery(actor, delivery.pk),
        inside(committed, switch_off),
    )

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_INACTIVE,
    )
    tasks.send_delivery(delivery.pk)
    assert receiver.requests == []
    assert DeliveryAttempt.objects.filter(delivery=delivery).count() == 0


def test_a_retry_waiting_on_a_purge_sees_the_content_it_removed(
    committed, actor, published
):
    """The purge locks the deliveries, strips their notification and commits; the
    retry, waiting on the delivery's lock, reads the notification afterwards."""
    delivery = failed_delivery(create_destination())

    def purge() -> None:
        list(Delivery.objects.select_for_update(no_key=True).filter(pk=delivery.pk))
        history.strip_notifications(
            Notification.objects.filter(pk=delivery.notification_id),
            database_clock(),
        )

    second = while_the_first_holds(
        purge,
        inside(committed, answer_of(lambda: resend.retry_delivery(actor, delivery.pk))),
    )

    assert second == "content_purged"
