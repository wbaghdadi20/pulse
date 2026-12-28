"""Claims racing each other and a destination's change, on two real connections: the
first holds its transaction open until the second waits on one of its locks, then
commits. The rows are committed for the other connection to see them, so there is no
test transaction: `committed` empties acme's tables afterwards."""

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection, transaction

from accounts.models import User
from core import mail, pipeline
from core.db import database_clock
from core.models import OutgoingMail
from notifications import deliveries, ping, services, sweep, tasks
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    DestinationStatus,
    Reason,
)
from notifications.strategies import Outcome
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from tests.conftest import client_for, create_destination, membership_of
from tests.monitors.test_claim import on_another_connection
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us
from tests.notifications.test_channels import email_destination
from tests.teams.test_team_delete_race import while_the_first_holds

AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
EMAIL = "delivery-race-admin@example.com"


def inside(org: Organization, work: Callable[[], Any]) -> Callable[[], Any]:
    """`work` for the other connection, which starts in public."""

    def run() -> Any:
        with org:
            return work()

    return run


@pytest.fixture
def actor(committed) -> Iterator[Actor]:
    user = User.objects.create_user(EMAIL)
    try:
        yield Actor.of(
            membership_of(user, role=Membership.Role.ADMIN), SecondFactor.PROVEN
        )
    finally:
        Membership.objects.filter(user=user).delete()
        user.delete()


def pending(destination, key: str = "report:1") -> Delivery:
    notification = services.notify(
        kind="report.ready",
        payload={},
        destination_ids=[destination.pk],
        dedup_key=key,
        occurred_at=datetime.now(UTC),
    )
    return notification.deliveries.get()


def test_two_claims_of_one_delivery_one_takes_it(committed, published):
    delivery = pending(create_destination())

    second = while_the_first_holds(
        lambda: deliveries.claim(committed, delivery.pk),
        inside(committed, lambda: deliveries.claim(committed, delivery.pk)),
    )

    assert second == deliveries.Refused.IN_FLIGHT
    assert DeliveryAttempt.objects.filter(delivery=delivery).count() == 1


def test_two_deliveries_to_one_destination_one_waits_for_the_other(
    committed, published
):
    destination = create_destination()
    first, other = pending(destination), pending(destination, "report:2")

    second = while_the_first_holds(
        lambda: deliveries.claim(committed, first.pk),
        inside(committed, lambda: deliveries.claim(committed, other.pk)),
    )

    assert second == deliveries.Refused.WAIT_PACING


def test_a_sweep_never_waits_for_a_claim_and_its_message_finds_the_delivery_in_flight(
    committed, published
):
    """The sweep takes no lock: it reads the committed row, pending, while a claim
    holds it, and the claim decides what its message does."""
    delivery = pending(create_destination())
    Delivery.objects.filter(pk=delivery.pk).update(
        next_attempt_at=delivery.next_attempt_at - timedelta(minutes=3)
    )
    published.clear()

    swept = while_the_first_holds(
        lambda: deliveries.claim(committed, delivery.pk),
        inside(committed, sweep.sweep),
        second_waits=False,
    )

    assert swept == 1
    (message,) = published
    tasks.send_delivery(*message.args)
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENDING
    assert DeliveryAttempt.objects.filter(delivery=delivery).count() == 1


def test_a_claim_refused_for_a_busy_lock_leaves_its_delivery_to_its_next_message(
    committed, published, monkeypatch
):
    """Its message comes again in AGAIN_IN_S, so no sweep queues another."""
    monkeypatch.setattr(deliveries, "CLAIM_LOCK_WAIT_MS", 100)
    destination = create_destination()
    holder, waiting = pending(destination), pending(destination, "report:2")
    Delivery.objects.filter(pk=waiting.pk).update(
        next_attempt_at=waiting.next_attempt_at - timedelta(minutes=3)
    )

    answer = while_the_first_holds(
        lambda: deliveries.claim(committed, holder.pk),
        inside(committed, lambda: deliveries.claim(committed, waiting.pk)),
        second_waits=False,
    )

    assert answer == deliveries.Refused.BUSY
    assert sweep.overdue_heads(database_clock()) == []


def test_a_claim_after_a_switch_off_commits_finds_its_delivery_skipped(
    committed, published, actor
):
    destination = create_destination()
    delivery = pending(destination)

    second = while_the_first_holds(
        lambda: services.change_destination(
            actor, destination.pk, {"status": "inactive"}, recent_password=True
        ),
        inside(committed, lambda: deliveries.claim(committed, delivery.pk)),
    )

    assert second == deliveries.Refused.ENDED
    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_INACTIVE,
    )


def test_a_switch_off_waits_for_a_claim_and_leaves_the_attempt_to_finish(
    committed, published, actor
):
    destination = create_destination()
    delivery = pending(destination)
    claimed: list[Any] = []

    answer = while_the_first_holds(
        lambda: claimed.append(deliveries.claim(committed, delivery.pk)),
        inside(
            committed,
            lambda: services.change_destination(
                actor, destination.pk, {"status": "inactive"}, recent_password=True
            ),
        ),
    )

    assert answer is None
    (taken,) = claimed
    assert isinstance(taken, deliveries.Claimed)
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENDING
    ended = deliveries.record(taken, Outcome(AttemptOutcome.ERROR, error="timeout"), 5)

    assert ended == DeliveryStatus.SKIPPED
    delivery.refresh_from_db()
    assert delivery.reason == Reason.DESTINATION_INACTIVE
    destination.refresh_from_db()
    assert destination.status == DestinationStatus.INACTIVE


def switch(org: Organization, actor: Actor, destination, status: str) -> None:
    """Committed on another connection."""
    on_another_connection(
        org,
        lambda: services.change_destination(
            actor, destination.pk, {"status": status}, recent_password=True
        ),
    )
    destination.refresh_from_db()
    assert destination.status == status


def claimed_by_a_worker(org: Organization, delivery: Delivery) -> deliveries.Claimed:
    claimed = deliveries.claim(org, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    return claimed


def state(delivery: Delivery) -> tuple[str, str, int, list[Any]]:
    delivery.refresh_from_db()
    rows = DeliveryAttempt.objects.filter(delivery=delivery).order_by("number")
    return (
        delivery.status,
        delivery.reason,
        delivery.attempts,
        [row.outcome for row in rows],
    )


def test_a_switch_off_between_the_claim_and_the_request_ends_the_delivery_unsent(
    committed, published, actor, receiver
):
    destination = create_destination()
    delivery = pending(destination)
    claimed = claimed_by_a_worker(committed, delivery)

    switch(committed, actor, destination, "inactive")

    assert deliveries.attempt(claimed) is None
    assert receiver.requests == []
    assert state(delivery) == ("skipped", "destination_inactive", 0, [])


def test_a_deletion_between_the_claim_and_the_request_ends_the_delivery_unsent(
    committed, published, actor, receiver
):
    destination = create_destination()
    delivery = pending(destination)
    claimed = claimed_by_a_worker(committed, delivery)

    on_another_connection(
        committed,
        lambda: services.delete_destination(actor, destination.pk, confirm=True),
    )

    assert deliveries.attempt(claimed) is None
    assert receiver.requests == []
    assert state(delivery) == ("skipped", "destination_deleted", 0, [])


def test_a_last_attempt_stopped_by_a_switch_off_is_skipped_and_keeps_the_earlier_ones(
    committed, published, actor, receiver
):
    destination = create_destination()
    delivery = pending(destination)
    refused = Outcome(AttemptOutcome.REJECTED, status_code=503, error="503")
    deliveries.record(claimed_by_a_worker(committed, delivery), refused, 5)
    now = database_clock()
    Delivery.objects.filter(pk=delivery.pk).update(
        next_attempt_at=now, cycle_started_at=now - deliveries.window()
    )
    last = claimed_by_a_worker(committed, delivery)

    switch(committed, actor, destination, "inactive")

    assert deliveries.attempt(last) is None
    assert state(delivery) == (
        "skipped",
        "destination_inactive",
        1,
        [AttemptOutcome.REJECTED],
    )


def test_deliveries_stopped_by_a_switch_off_leave_their_places_to_others_at_once(
    committed, published, actor, receiver
):
    first, second, healthy = (
        create_destination(f"d{n}", f"https://d{n}.example/hook") for n in range(3)
    )
    stopped = [
        claimed_by_a_worker(committed, pending(destination, f"report:{destination.pk}"))
        for destination in (first, second)
    ]
    waiting = pending(healthy, "report:healthy")
    assert deliveries.claim(committed, waiting.pk) == deliveries.Refused.WAIT_PACING

    for destination, claimed in zip((first, second), stopped, strict=True):
        switch(committed, actor, destination, "inactive")
        assert deliveries.attempt(claimed) is None

    claimed_by_a_worker(committed, waiting)


def test_a_worker_whose_delivery_was_taken_over_does_not_end_it(
    committed, published, actor, receiver
):
    destination = create_destination()
    delivery = pending(destination)
    late = claimed_by_a_worker(committed, delivery)
    Delivery.objects.filter(pk=delivery.pk).update(
        lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)
    )
    on_another_connection(committed, lambda: deliveries.claim(committed, delivery.pk))
    switch(committed, actor, destination, "inactive")

    assert deliveries.attempt(late) is None

    assert receiver.requests == []
    assert state(delivery) == ("sending", "", 2, [AttemptOutcome.LEASE_LOST, None])


def test_a_destination_switched_on_again_as_the_worker_stops_keeps_its_delivery(
    committed, published, actor, receiver, monkeypatch
):
    destination = create_destination()
    delivery = pending(destination)
    claimed = claimed_by_a_worker(committed, delivery)
    switch(committed, actor, destination, "inactive")
    still_holds = deliveries.still_holds

    def switched_on_after_the_read(claimed: deliveries.Claimed) -> bool:
        held = still_holds(claimed)
        switch(committed, actor, destination, "active")
        return held

    monkeypatch.setattr(deliveries, "still_holds", switched_on_after_the_read)

    assert deliveries.attempt(claimed) is None

    assert receiver.requests == []
    assert state(delivery) == ("sending", "", 1, [None])


def test_a_claim_after_a_delete_commits_finds_its_delivery_skipped(
    committed, published, actor
):
    destination = create_destination()
    delivery = pending(destination)

    second = while_the_first_holds(
        lambda: services.delete_destination(actor, destination.pk, confirm=True),
        inside(committed, lambda: deliveries.claim(committed, delivery.pk)),
    )

    assert second == deliveries.Refused.ENDED
    delivery.refresh_from_db()
    assert delivery.reason == Reason.DESTINATION_DELETED


def test_a_delete_over_http_waits_for_a_claim(committed, published, actor):
    destination = create_destination()
    delivery = pending(destination)
    user = User.objects.get(email=EMAIL)

    answer = while_the_first_holds(
        lambda: deliveries.claim(committed, delivery.pk),
        lambda: client_for(user).delete(
            f"/destinations/{destination.pk}/?confirm=true"
        ),
    )

    assert answer.status_code == 204
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENDING


def test_a_late_record_waits_for_the_takeover_and_then_changes_nothing(
    committed, published
):
    delivery = pending(create_destination())
    first = deliveries.claim(committed, delivery.pk)
    assert isinstance(first, deliveries.Claimed)
    Delivery.objects.filter(pk=delivery.pk).update(
        lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)
    )
    late = Outcome(AttemptOutcome.SENT, status_code=200)

    answer = while_the_first_holds(
        lambda: deliveries.claim(committed, delivery.pk),
        inside(committed, lambda: deliveries.record(first, late, 5)),
    )

    assert answer is None
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENDING, 2)
    outcomes = DeliveryAttempt.objects.filter(delivery=delivery).order_by("number")
    assert [a.outcome for a in outcomes] == [AttemptOutcome.LEASE_LOST, None]


def test_three_deliveries_of_one_organization_two_are_sent_at_once(
    committed, published
):
    """Three destinations: one each is allowed, two at once for the organization."""
    under_way, first, third = (
        pending(
            create_destination(f"d{n}", f"https://d{n}.example/hook"), f"report:{n}"
        )
        for n in range(3)
    )
    assert isinstance(deliveries.claim(committed, under_way.pk), deliveries.Claimed)
    claimed: list[Any] = []

    answer = while_the_first_holds(
        lambda: claimed.append(deliveries.claim(committed, first.pk)),
        inside(committed, lambda: deliveries.claim(committed, third.pk)),
    )

    (taken,) = claimed
    assert isinstance(taken, deliveries.Claimed)
    assert answer == deliveries.Refused.WAIT_PACING
    third.refresh_from_db()
    assert third.status == DeliveryStatus.PENDING


# --- health (docs/adr/0063) ----------------------------------------------------------


def two_in_flight(destination) -> tuple[deliveries.Claimed, deliveries.Claimed]:
    """Two attempts to one destination at once, as after a lease taken over while its
    worker still ran: each claimed while the other's row was set aside."""
    first, second = pending(destination), pending(destination, "report:2")
    taken = deliveries.claim(Organization.objects.get(slug="acme"), first.pk)
    assert isinstance(taken, deliveries.Claimed)
    Delivery.objects.filter(pk=first.pk).update(
        status=DeliveryStatus.FAILED,
        reason="send_failed",
        lease_token=None,
        lease_expires_at=None,
    )
    other = deliveries.claim(Organization.objects.get(slug="acme"), second.pk)
    assert isinstance(other, deliveries.Claimed)
    Delivery.objects.filter(pk=first.pk).update(
        status=DeliveryStatus.SENDING,
        reason="",
        lease_token=taken.token,
        lease_expires_at=datetime(2100, 1, 1, tzinfo=UTC),
    )
    return taken, other


def test_two_records_to_one_destination_queue_and_both_are_kept(
    committed, published, monkeypatch
):
    """The second asks for the destination once the first holds it and before the
    first writes its health. Were both to hold it shared, each would then wait for
    the other to write: a deadlock."""
    destination = create_destination()
    taken, other = two_in_flight(destination)
    failed = Outcome(AttemptOutcome.ERROR, error="timeout")
    accepted = Outcome(AttemptOutcome.SENT, status_code=200)
    answers: list[Any] = []

    def record_the_other() -> None:
        try:
            answers.append(
                inside(committed, lambda: deliveries.record(other, accepted, 5))()
            )
        except Exception as exc:
            answers.append(exc)
        finally:
            connection.close()

    second = threading.Thread(target=record_the_other)
    observed = deliveries.observed

    def first_lets_the_second_in(*args: Any) -> None:
        if threading.current_thread() is not second:
            second.start()
            wait_until_someone_waits_for_us()
        observed(*args)

    monkeypatch.setattr(deliveries, "observed", first_lets_the_second_in)

    deliveries.record(taken, failed, 5)
    second.join(timeout=10)

    assert not second.is_alive(), "the second record never ended"
    assert answers == [DeliveryStatus.SENT]
    destination.refresh_from_db()
    assert destination.last_outcome == "ok"
    assert [a.outcome for a in DeliveryAttempt.objects.order_by("delivery_id")] == [
        AttemptOutcome.ERROR,
        AttemptOutcome.SENT,
    ]


def test_a_ping_written_while_a_record_holds_the_destination_waits_and_wins(
    committed, published
):
    destination = create_destination()
    taken, _ = two_in_flight(destination)

    while_the_first_holds(
        lambda: deliveries.record(taken, Outcome(AttemptOutcome.ERROR, error="x"), 5),
        inside(
            committed,
            lambda: ping.written(
                destination.pk, Outcome(AttemptOutcome.SENT, status_code=200), 7
            ),
        ),
    )

    destination.refresh_from_db()
    assert (destination.last_outcome, destination.last_ping_status_code) == ("ok", 200)


def test_two_workers_at_the_last_mail_place_send_one_and_the_other_was_never_tried(
    committed, published, settings, monkeypatch
):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_EMAIL_MAX_PER_MINUTE = 1
    monkeypatch.setattr(
        mail, "deliver", lambda *a, **k: mail.SentMail("<x@pulse.test>", 250, "ok")
    )
    both_claimed = threading.Barrier(2, timeout=10)
    real = deliveries.attempt

    def together(claimed: deliveries.Claimed) -> Any:
        both_claimed.wait()
        return real(claimed)

    monkeypatch.setattr(deliveries, "attempt", together)
    first, second = (
        pending(email_destination(f"box{n}@acme.test", name=f"box {n}"), f"report:{n}")
        for n in range(2)
    )

    def other_worker() -> None:
        try:
            inside(committed, lambda: tasks.send_delivery(second.pk))()
        finally:
            connection.close()

    try:
        other = threading.Thread(target=other_worker, daemon=True)
        other.start()
        tasks.send_delivery(first.pk)
        other.join(timeout=10)
        assert not other.is_alive()
    finally:
        OutgoingMail.objects.all().delete()

    rows = Delivery.objects.order_by("status").values_list("status", "attempts")
    assert list(rows) == [("pending", 0), ("sent", 1)]
    assert DeliveryAttempt.objects.count() == 1


def test_while_the_mail_lock_is_held_the_pipeline_says_mail_does_not_leave(
    committed, published, settings, monkeypatch
):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    monkeypatch.setattr(mail, "LOCK_WAIT_MS", 50)
    waiting = [
        pending(email_destination(f"box{n}@acme.test", name=f"box {n}"), f"report:{n}")
        for n in range(5)
    ]
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [mail.MAIL_LOCK])
                held.set()
                release.wait(20)
        finally:
            connection.close()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(5)
        for delivery in waiting:
            tasks.send_delivery(delivery.pk)
        verdict = pipeline.delivering()
    finally:
        release.set()
        holder.join(timeout=10)

    assert not verdict.ok
    assert set(Delivery.objects.values_list("status", flat=True)) == {"pending"}
