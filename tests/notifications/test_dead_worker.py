"""A delivery whose worker died is tried again while its age allows, whatever its retry
window says, and a message that kills every worker ends (ADR 0054). The worker that dies
claims on a connection of its own and never records; the next one runs the task on the
test's. The rows are committed (`committed`), the database's clock is pinned."""

from contextlib import suppress
from datetime import timedelta
from itertools import pairwise

import httpx
import pytest
from django.db import OperationalError, connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Q

from notifications import deliveries, tasks
from notifications.models import (
    WAITING,
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    Reason,
)
from orgs.models import Organization
from tests.monitors.test_claim import on_another_connection
from tests.notifications.conftest import Clock, Receiver, notify, webhook
from tests.teams.test_team_delete_race import while_the_first_holds

HOST = "general.example"
LOST = AttemptOutcome.LEASE_LOST
SENT = AttemptOutcome.SENT

pytestmark = pytest.mark.usefixtures("published")


@pytest.fixture
def general(committed, clock) -> Destination:
    return webhook("general", HOST)


@pytest.fixture
def delivery(general) -> Delivery:
    made: Delivery = notify([general]).deliveries.get()
    return made


def dies(org: Organization, delivery: Delivery, *, after_the_request: bool) -> None:
    """A worker takes the delivery and dies, before its request or right after it."""

    def work() -> bool:
        claimed = deliveries.claim(org, delivery.pk)
        assert isinstance(claimed, deliveries.Claimed)
        if after_the_request:
            assert deliveries.attempt(claimed) is not None
        return True

    assert on_another_connection(org, work)


def run(delivery: Delivery) -> None:
    tasks.send_delivery(delivery.pk)
    delivery.refresh_from_db()


def outcomes(delivery: Delivery) -> list[str | None]:
    rows = DeliveryAttempt.objects.filter(delivery=delivery).order_by("number")
    return [row.outcome for row in rows]


def ids_received(receiver: Receiver) -> list[str]:
    return [request.headers["webhook-id"] for request in receiver.requests]


IN_ITS_WINDOW = timedelta(minutes=10)
AT_ITS_WINDOWS_END = timedelta(minutes=30)
JUST_YOUNG_ENOUGH = timedelta(hours=48) - timedelta(microseconds=1)

back_after = pytest.mark.parametrize(
    "away",
    [IN_ITS_WINDOW, AT_ITS_WINDOWS_END, JUST_YOUNG_ENOUGH],
    ids=["in the window", "at its end", "just young enough"],
)


# --- a worker's death ends no alert ----------------------------------------------------


@back_after
def test_a_worker_that_died_before_its_request_loses_no_alert(
    committed, delivery, receiver, clock, away
):
    dies(committed, delivery, after_the_request=False)
    clock.advance(seconds=away.total_seconds())

    run(delivery)

    assert (delivery.status, delivery.reason) == (DeliveryStatus.SENT, "")
    assert outcomes(delivery) == [LOST, SENT]
    assert ids_received(receiver) == [str(delivery.public_id)]


@back_after
def test_a_worker_that_died_after_its_request_leaves_a_repeat_with_the_same_id(
    committed, delivery, receiver, clock, away
):
    dies(committed, delivery, after_the_request=True)
    clock.advance(seconds=away.total_seconds())

    run(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert outcomes(delivery) == [LOST, SENT]
    assert ids_received(receiver) == [str(delivery.public_id)] * 2


def test_past_its_age_limit_it_expires_and_nothing_is_sent(
    committed, delivery, receiver, clock
):
    dies(committed, delivery, after_the_request=False)
    clock.advance(hours=48)

    run(delivery)

    assert (delivery.status, delivery.reason, delivery.last_error) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
        "lease_lost",
    )
    assert outcomes(delivery) == [LOST]
    assert receiver.requests == []


def test_past_its_window_a_destination_switched_off_meanwhile_is_sent_nothing(
    committed, delivery, general, receiver, clock
):
    dies(committed, delivery, after_the_request=False)
    Destination.objects.filter(pk=general.pk).update(status=DestinationStatus.INACTIVE)
    clock.advance(minutes=31)

    run(delivery)

    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_INACTIVE,
    )
    assert receiver.requests == []


def test_a_new_try_after_the_window_that_fails_in_the_ordinary_way_ends_it(
    committed, delivery, receiver, clock
):
    receiver.answer(HOST, httpx.Response(503))
    dies(committed, delivery, after_the_request=False)
    clock.advance(minutes=31)

    run(delivery)

    assert (delivery.status, delivery.reason, delivery.last_error) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
        "503",
    )
    assert outcomes(delivery) == [LOST, AttemptOutcome.REJECTED]


def test_two_workers_find_it_after_its_window_one_sends(
    committed, delivery, receiver, clock
):
    dies(committed, delivery, after_the_request=False)
    clock.advance(minutes=31)

    def second() -> deliveries.Claimed | deliveries.Refused:
        with committed:
            return deliveries.claim(committed, delivery.pk)

    answer = while_the_first_holds(
        lambda: deliveries.claim(committed, delivery.pk), second
    )

    assert answer == deliveries.Refused.IN_FLIGHT
    assert outcomes(delivery) == [LOST, None]


def test_an_opening_and_its_ending_arrive_in_order_after_the_window(
    committed, general, receiver, clock
):
    incident = {"ordering_key": "incident:1"}
    opening = notify([general], dedup_key="opened", **incident).deliveries.get()
    dies(committed, opening, after_the_request=False)
    ending = notify(
        [general], dedup_key="resolved", sequence=2, closes=True, **incident
    ).deliveries.get()
    clock.advance(minutes=31)

    run(ending)
    assert ending.status == DeliveryStatus.PENDING, "it waits for its opening"
    run(opening)
    run(ending)

    assert ids_received(receiver) == [str(opening.public_id), str(ending.public_id)]


# --- Postgres lost during the claim ----------------------------------------------------


def lose_postgres_at_the_next_commit(
    monkeypatch: pytest.MonkeyPatch, *, committed_first: bool
) -> None:
    """The connection ends before Postgres has the COMMIT, or once it is done and only
    its answer is lost."""
    real = BaseDatabaseWrapper.commit
    lost: list[bool] = []

    def commit(self: BaseDatabaseWrapper) -> None:
        if lost:
            return real(self)
        lost.append(True)
        if committed_first:
            real(self)
        self.connection.close()
        raise OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(BaseDatabaseWrapper, "commit", commit)


@pytest.mark.parametrize(
    ("committed_first", "left", "tries"),
    [
        (False, DeliveryStatus.PENDING, [SENT]),
        (True, DeliveryStatus.SENDING, [LOST, SENT]),
    ],
    ids=["the claim is undone", "only its answer is lost"],
)
def test_postgres_lost_at_the_claims_commit_loses_no_alert(
    delivery, receiver, clock, monkeypatch, committed_first, left, tries
):
    lose_postgres_at_the_next_commit(monkeypatch, committed_first=committed_first)
    with pytest.raises(OperationalError):
        tasks.send_delivery(delivery.pk)
    connection.close()
    delivery.refresh_from_db()
    assert delivery.status == left
    clock.advance(minutes=31)

    run(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert outcomes(delivery) == tries
    assert ids_received(receiver) == [str(delivery.public_id)]


# --- a message that kills its worker ---------------------------------------------------


def kills_its_worker(request: httpx.Request) -> httpx.Response:
    raise SystemExit


def next_try(delivery: Delivery, clock: Clock) -> None:
    """The next worker's, as soon as one may: at the end of the dead one's lease, or
    when the retry is due."""
    delivery.refresh_from_db()
    if delivery.status == DeliveryStatus.SENDING:
        assert delivery.lease_expires_at is not None
        clock.to(delivery.lease_expires_at)
    else:
        clock.to(max(clock.now, delivery.next_attempt_at))
    with suppress(SystemExit):
        tasks.send_delivery(delivery.pk)
    delivery.refresh_from_db()


def try_until_it_ends(delivery: Delivery, clock: Clock) -> None:
    for _ in range(200):
        next_try(delivery, clock)
        if delivery.status not in WAITING:
            return
    raise AssertionError("it comes round for ever")


def test_a_message_that_kills_its_worker_is_given_up_after_twenty(
    delivery, receiver, clock, caplog
):
    receiver.answer(HOST, kills_its_worker)

    try_until_it_ends(delivery, clock)

    assert (delivery.status, delivery.reason, delivery.last_error) == (
        DeliveryStatus.FAILED,
        Reason.SEND_FAILED,
        "lease_lost",
    )
    assert outcomes(delivery) == [LOST] * 20
    assert ids_received(receiver) == [str(delivery.public_id)] * 20
    assert f"delivery_failed: {delivery.pk}, send_failed" in caplog.text


def test_the_waits_between_a_messages_kills_double_up_to_an_hour(
    delivery, receiver, clock
):
    receiver.answer(HOST, kills_its_worker)

    try_until_it_ends(delivery, clock)

    starts = list(
        DeliveryAttempt.objects.filter(delivery=delivery)
        .order_by("number")
        .values_list("started_at", flat=True)
    )
    waits = [
        (later - earlier - deliveries.LEASE).total_seconds()
        for earlier, later in pairwise(starts)
    ]
    assert waits[0] == 0, "one death is no pattern: tried again at once"
    longest = [15, 30, 60, 120, 240, 480, 960, 1920, *[3600] * 10]
    for wait, most in zip(waits[1:], longest, strict=True):
        assert most / 2 <= wait <= most


def test_a_wait_after_two_deaths_is_queued_and_no_copy_starts_it_sooner(
    delivery, receiver, clock, published
):
    receiver.answer(HOST, kills_its_worker, kills_its_worker, httpx.Response(200))
    next_try(delivery, clock)
    next_try(delivery, clock)
    published.clear()

    next_try(delivery, clock)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.next_attempt_at > clock.now
    (message,) = published
    assert message.args == (delivery.pk,)
    assert message.options["eta"] == delivery.next_attempt_at
    run(delivery)
    assert len(receiver.requests) == 2

    next_try(delivery, clock)
    assert delivery.status == DeliveryStatus.SENT
    assert len(receiver.requests) == 3


def test_an_outage_longer_than_the_wait_leaves_nothing_to_wait_for(
    delivery, receiver, clock
):
    receiver.answer(HOST, *[kills_its_worker] * 11, httpx.Response(200))
    while len(receiver.requests) < 11:
        next_try(delivery, clock)
    clock.advance(minutes=61)

    run(delivery)

    assert delivery.status == DeliveryStatus.SENT


def test_a_recorded_failure_between_the_kills_does_not_start_the_count_again(
    delivery, receiver, clock
):
    receiver.answer(
        HOST, *[kills_its_worker] * 5, httpx.Response(503), kills_its_worker
    )

    try_until_it_ends(delivery, clock)

    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.SEND_FAILED,
    )
    assert outcomes(delivery) == [LOST] * 5 + ["rejected"] + [LOST] * 15


def test_workers_that_die_for_seven_hours_end_no_alert(general, receiver, clock):
    receiver.answer(HOST, kills_its_worker)
    waiting = [
        notify([general], dedup_key=f"report:{n}").deliveries.get() for n in range(4)
    ]
    for _ in range(7 * 60):
        clock.advance(minutes=1)
        due = Q(status=DeliveryStatus.PENDING, next_attempt_at__lte=clock.now)
        dead = Q(status=DeliveryStatus.SENDING, lease_expires_at__lte=clock.now)
        for pk in Delivery.objects.filter(due | dead).values_list("pk", flat=True):
            with suppress(SystemExit):
                tasks.send_delivery(pk)
    receiver.answer(HOST, httpx.Response(200))
    clock.advance(minutes=61)

    for delivery in waiting:
        run(delivery)

    assert {delivery.status for delivery in waiting} == {DeliveryStatus.SENT}


def test_an_opening_that_kills_its_workers_ends_and_lets_its_ending_go(
    general, receiver, clock, published
):
    incident = {"ordering_key": "incident:1"}
    opening = notify([general], dedup_key="opened", **incident).deliveries.get()
    ending = notify(
        [general], dedup_key="resolved", sequence=2, closes=True, **incident
    ).deliveries.get()
    receiver.answer(HOST, *[kills_its_worker] * 20, httpx.Response(200))
    try_until_it_ends(opening, clock)
    assert opening.status == DeliveryStatus.FAILED
    assert ending.pk in [message.args[0] for message in published]

    run(ending)

    assert ending.status == DeliveryStatus.SENT
