"""An organization's full hour (`deliveries_per_hour`, docs/adr/0054): who waits in line,
who is woken, and what waiting costs."""

import heapq
import random
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
import pytest

from notifications import deliveries, lines, sweep
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Reason,
)
from orgs.limits import Limits
from tests.notifications.conftest import START, Clock, notify, webhook
from tests.notifications.test_deliveries import only
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def general(acme) -> Destination:
    return webhook("general", "general.example")


@pytest.fixture
def oncall(acme) -> Destination:
    return webhook("on-call", "oncall.example")


def an_hour(monkeypatch, allowed: int) -> None:
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=allowed)
    )


def made(destination: Destination, key: str) -> Delivery:
    return only(notify([destination], dedup_key=key))


def used(destination: Destination, allowed: int, send, over: timedelta = HOUR) -> None:
    """The hour is full: its attempts were made evenly in the first `over` of it, and
    the oldest is about to leave."""
    sent = made(destination, "report:used")
    send(sent)
    sent.attempt_rows.all().delete()
    DeliveryAttempt.objects.bulk_create(
        DeliveryAttempt(
            delivery=sent,
            number=n + 1,
            started_at=START - HOUR + (n + 1) * over / allowed,
            target_shown="",
        )
        for n in range(allowed)
    )


@pytest.fixture
def run(
    acme, send, published, clock, django_capture_on_commit_callbacks
) -> Callable[..., list[int]]:
    """The queue and beat: every message in order, 5 to 50 ms late, and the sweep each
    minute, until none waits or `until`. The delivery each message was for."""
    late = random.Random(7)

    def swept() -> None:
        with django_capture_on_commit_callbacks(execute=True):
            sweep.sweep()
            lines.wake()

    def go(waiting: list[Delivery], until: datetime | None = None) -> list[int]:
        messages: list[tuple[datetime, int, int]] = []
        ran: list[int] = []
        next_sweep = clock.now + MINUTE

        def take() -> None:
            for message in published:
                wait = timedelta(seconds=message.options.get("countdown") or 0)
                at = message.options.get("eta") or clock.now + wait
                put(message.args[0], at)
            published.clear()

        def put(pk: int, at: datetime) -> None:
            at += timedelta(milliseconds=late.randint(5, 50))
            heapq.heappush(messages, (at, len(ran) + len(messages), pk))

        published.clear()
        for delivery in waiting:
            put(delivery.pk, clock.now)
        pending = Delivery.objects.filter(status=DeliveryStatus.PENDING)
        while until is None or clock.now < until:
            if messages and messages[0][0] < next_sweep:
                at, _, pk = heapq.heappop(messages)
                clock.to(max(clock.now, at))
                send(Delivery.objects.get(pk=pk))
                ran.append(pk)
            elif not pending.exists():
                break
            else:
                clock.to(max(clock.now, next_sweep))
                next_sweep += MINUTE
                swept()
            take()
        return ran

    return go


def until_a_place_is_free(clock: Clock) -> None:
    """The first of START left the hour just now; the sweep has not seen it yet."""
    clock.to(START + 59 * MINUTE)
    lines.keep_the_line(clock.now)
    clock.to(START + HOUR)


def in_order_sent(waiting: list[Delivery]) -> list[int]:
    sent = Delivery.objects.filter(
        pk__in=[d.pk for d in waiting], status=DeliveryStatus.SENT
    )
    return list(sent.order_by("sent_at").values_list("pk", flat=True))


# --- the line -------------------------------------------------------------------------


@pytest.mark.parametrize("n", [30, 90])
@pytest.mark.parametrize("over", [HOUR, MINUTE])
def test_the_line_is_sent_in_order_with_two_messages_each(
    general, receiver, send, run, clock, monkeypatch, n, over
):
    """Places come back one a minute, or all within one. The first in the line may find
    a place as it comes, and need one message only."""
    an_hour(monkeypatch, 60)
    used(general, 60, send, over)
    waiting = [made(general, f"report:{i}") for i in range(n)]

    ran = run(waiting)

    # The first messages come 5 to 50 ms late, in any order: the line is by age.
    assert in_order_sent(waiting) == [d.pk for d in waiting]
    assert 2 * n - 1 <= len(ran) <= 2 * n
    last = START + (n * MINUTE if over == HOUR else (n - 1) // 60 * HOUR + MINUTE)
    assert last <= clock.now <= last + 2 * MINUTE


def test_one_in_the_line_has_no_message_and_never_looks_overdue(
    general, receiver, send, run, clock, monkeypatch, published
):
    an_hour(monkeypatch, 1)
    send(made(general, "report:0"))
    waiting = made(general, "report:1")
    published.clear()

    send(waiting)

    assert (waiting.status, waiting.last_error) == ("pending", "no_room")
    assert published == []
    for _ in range(59):
        assert START < waiting.next_attempt_at <= clock.now + HOUR
        assert run([], until=clock.now + MINUTE) == []
        waiting.refresh_from_db()
        assert waiting.next_attempt_at > clock.now
    run([])
    waiting.refresh_from_db()
    assert waiting.status == DeliveryStatus.SENT


def test_a_new_delivery_does_not_pass_the_line(
    general, oncall, receiver, send, clock, monkeypatch, published
):
    """It arrives when a place is free and before the sweep has seen it."""
    an_hour(monkeypatch, 1)
    send(made(general, "report:0"))
    waiting = made(general, "report:waiting")
    send(waiting)
    until_a_place_is_free(clock)
    new = made(oncall, "report:new")
    published.clear()

    send(new)

    assert (new.status, new.last_error) == ("pending", "no_room")
    assert [message.args for message in published] == [(waiting.pk,)]
    send(waiting)
    assert waiting.status == DeliveryStatus.SENT


def test_a_new_delivery_goes_at_once_when_the_line_waits_for_a_busy_destination(
    acme, general, oncall, receiver, send, clock, monkeypatch, published
):
    an_hour(monkeypatch, 5)
    for i in range(5):
        send(made(general, f"report:{i}"))
    waiting = [made(general, f"report:waiting:{i}") for i in range(5)]
    for delivery in waiting:
        send(delivery)
    until_a_place_is_free(clock)
    assert deliveries.serve_the_line(acme) == 1
    claimed = deliveries.claim(acme, waiting[0].pk)
    assert isinstance(claimed, deliveries.Claimed)  # and it is still being sent

    new = made(oncall, "report:new")
    published.clear()
    send(new)
    assert [message.args for message in published] == [(new.pk,)]
    send(new)

    assert new.status == DeliveryStatus.SENT


@pytest.mark.parametrize("ends", ["deleted", "switched_off"])
def test_the_line_moves_up_when_the_destination_ahead_goes(
    general, oncall, receiver, send, run, clock, monkeypatch, ends
):
    """250 wait ahead at 5 an hour: 50 hours of places, more than the age limit."""
    an_hour(monkeypatch, 5)
    used(oncall, 5, send)
    ahead = [made(general, f"report:{i}") for i in range(250)]
    behind = made(oncall, "report:behind")
    run([*ahead, behind], until=START + 5 * MINUTE)
    admin = client_of(person("admin@example.com"))
    if ends == "deleted":
        answer = admin.delete(f"/destinations/{general.pk}/?confirm=true")
    else:
        answer = admin.patch(
            f"/destinations/{general.pk}/", {"status": "inactive"}, format="json"
        )
    assert answer.status_code in (200, 204), answer.json()

    run([])

    behind.refresh_from_db()
    assert behind.status == DeliveryStatus.SENT
    assert clock.now <= START + 14 * MINUTE


def test_an_ending_in_the_line_does_not_block_its_opening_sent_again(
    acme, general, receiver, send, run, clock, monkeypatch, published
):
    """The ending was woken, and its message lost, just before its opening was sent
    again by hand. The opening needs the place the ending would hold."""
    an_hour(monkeypatch, 1)
    opening = made(general, "report:opening")
    send(opening)
    ending = made(general, "report:ending")
    Delivery.objects.filter(pk=ending.pk).update(
        ordering_key=opening.ordering_key, sequence=opening.sequence + 1
    )
    send(ending)
    until_a_place_is_free(clock)
    assert deliveries.serve_the_line(acme) == 1
    published.clear()
    Delivery.objects.filter(pk=opening.pk).update(
        status="failed", reason="receiver_refused", sent_at=None
    )
    deliveries.rearm(opening)
    send(made(general, "report:other"))

    run([opening])

    assert in_order_sent([opening, ending]) == [opening.pk, ending.pk]
    assert clock.now <= START + 3 * HOUR + 5 * MINUTE


def test_a_raised_limit_serves_the_line_at_the_next_sweep(
    general, receiver, send, run, clock, monkeypatch
):
    an_hour(monkeypatch, 1)
    waiting = [made(general, f"report:{i}") for i in range(5)]
    run(waiting, until=START + timedelta(seconds=30))

    an_hour(monkeypatch, 10)
    run([])

    assert len(in_order_sent(waiting)) == 5
    assert clock.now <= START + 3 * MINUTE


@pytest.mark.parametrize("tried_before", [0, 1])
def test_a_delivery_that_never_gets_a_place_expires_at_its_age_limit(
    general, oncall, receiver, send, run, clock, monkeypatch, settings, tried_before
):
    """Ten older ones wait for the same receiver, and three hours have room for eight."""
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 3
    an_hour(monkeypatch, 2)
    receiver.answer("general.example", httpx.Response(503))
    delivery = made(general, "report:last")
    for _ in range(tried_before):
        send(delivery)
    used(oncall, 2, send)
    ahead = [made(general, f"report:{i}") for i in range(10)]
    Delivery.objects.exclude(pk=delivery.pk).update(
        age_from=START - timedelta(seconds=1)
    )

    run([*ahead, delivery])

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
        tried_before,
    )
    assert START + 3 * HOUR <= clock.now <= START + 3 * HOUR + 5 * MINUTE


# --- how long a message may wait in the queue ------------------------------------------


def test_no_message_waits_as_long_as_the_brokers_visibility_timeout(
    general, clock, published, django_capture_on_commit_callbacks, acme
):
    """The broker gives it out a second time after an hour (kombu's default)."""
    delivery = made(general, "report:late")
    Delivery.objects.filter(pk=delivery.pk).update(next_attempt_at=START + HOUR)
    published.clear()

    deliveries.queue([delivery.pk], at=START + HOUR)
    with django_capture_on_commit_callbacks(execute=True):
        assert deliveries.claim(acme, delivery.pk) == deliveries.Refused.NOT_DUE

    first, again = published
    assert first.options["eta"] == START + HOUR / 2
    assert again.options["countdown"] == 1800
