"""A destination that is down: its retries wait while one of them is tried, and first
tries never wait (docs/adr/0054). The delays as properties: test_retry_policy.py; the
races: test_delivery_races.py."""

import logging
import random
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from django.db.models import Count

from core import mail
from core.pipeline import DELIVERY_OVERDUE
from notifications import deliveries, ping, sweep
from notifications.models import (
    WAITING,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Observed,
    Reason,
)
from orgs.limits import Limits
from tests.notifications.conftest import START, due, notify, webhook
from tests.notifications.test_channels import email_destination, worded
from tests.notifications.test_deliveries import only
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOST = "general.example"
DOWN = httpx.Response(503)
WELL = httpx.Response(200)
WINDOW = timedelta(minutes=30)


@pytest.fixture
def general(acme) -> Destination:
    return webhook("general", HOST)


def made(destination: Destination, key: str) -> Delivery:
    return only(notify([destination], dedup_key=key))


def retries_from(destination: Destination):
    destination.refresh_from_db()
    return destination.retries_from


def held(general, receiver, clock, send, n: int = 2) -> list[Delivery]:
    """`n` deliveries failed at START, then the first to come due was tried again, so
    the others wait for the next one: [the one tried twice, *the others]."""
    receiver.answer(HOST, DOWN)
    group = [made(general, f"report:{i}") for i in range(n)]
    for delivery in group:
        send(delivery)
    due(group[0], clock)
    clock.to(max(clock.now, retries_from(general)))
    send(group[0])
    assert group[0].cycle_attempts == 2
    assert retries_from(general) > clock.now
    return group


# --- who waits ------------------------------------------------------------------------


def test_a_retry_waits_while_the_destination_is_down(
    general, receiver, clock, send, published, caplog
):
    _, waiting = held(general, receiver, clock, send)
    asked, tried = len(receiver.requests), DeliveryAttempt.objects.count()
    Delivery.objects.filter(pk=waiting.pk).update(next_attempt_at=clock.now)
    published.clear()

    with caplog.at_level(logging.INFO, logger="notifications.deliveries"):
        send(waiting)

    until = retries_from(general)
    assert (waiting.status, waiting.next_attempt_at) == (DeliveryStatus.PENDING, until)
    assert (len(receiver.requests), DeliveryAttempt.objects.count()) == (asked, tried)
    assert [(p.args, p.options["eta"]) for p in published] == [((waiting.pk,), until)]
    assert [m for m in caplog.messages if "waits_for_destination" in m] == [
        f"delivery_waits_for_destination: {waiting.pk} until {until.isoformat()}"
    ]


def test_a_new_delivery_and_one_sent_again_by_hand_are_tried_at_once(
    general, receiver, clock, send
):
    _, waiting = held(general, receiver, clock, send)
    asked = len(receiver.requests)

    send(made(general, "report:new"))
    assert len(receiver.requests) == asked + 1

    Delivery.objects.filter(pk=waiting.pk).update(status="failed", reason="send_failed")
    deliveries.rearm(waiting)
    send(waiting)
    assert len(receiver.requests) == asked + 2


def test_a_first_try_that_fails_meanwhile_joins_the_wait(
    general, receiver, clock, send
):
    held(general, receiver, clock, send)
    until = retries_from(general)
    new = made(general, "report:new")

    send(new)

    assert retries_from(general) == until
    if new.next_attempt_at < until:
        due(new, clock)
        send(new)
    assert (new.next_attempt_at, new.attempts) == (until, 1)


def test_another_destination_and_another_organization_do_not_wait(
    acme, globex, general, receiver, clock, send
):
    held(general, receiver, clock, send)
    oncall = webhook("on-call", "oncall.example")
    receiver.answer("oncall.example", DOWN, WELL)
    receiver.answer("globex.example", DOWN, WELL)
    until = retries_from(general)

    mine = made(oncall, "report:on-call")
    send(mine)
    due(mine, clock)
    send(mine)
    assert mine.status == DeliveryStatus.SENT
    with globex:
        theirs = made(webhook("general", "globex.example"), "report:7")
        send(theirs)
        due(theirs, clock)
        send(theirs)
        assert theirs.status == DeliveryStatus.SENT
    assert retries_from(general) == until


# --- who is tried ---------------------------------------------------------------------


def due_again(delivery: Delivery, clock, attempts: int, **ago: float) -> None:
    Delivery.objects.filter(pk=delivery.pk).update(
        cycle_attempts=attempts, next_attempt_at=clock.now - timedelta(**ago)
    )


def test_of_the_due_retries_the_least_tried_goes_first(general, receiver, clock, send):
    often, seldom = held(general, receiver, clock, send)
    clock.to(retries_from(general))
    due_again(often, clock, 3)
    due_again(seldom, clock, 1)
    asked = len(receiver.requests)

    send(often)
    assert (often.status, often.next_attempt_at) == (DeliveryStatus.PENDING, clock.now)
    assert len(receiver.requests) == asked

    send(seldom)
    assert len(receiver.requests) == asked + 1
    assert seldom.cycle_attempts == 2


def test_nobody_gives_way_to_a_delivery_whose_message_is_lost(
    general, receiver, clock, send
):
    often, seldom = held(general, receiver, clock, send)
    clock.to(retries_from(general))
    due_again(often, clock, 3)
    due_again(seldom, clock, 1, minutes=2)

    send(often)

    assert often.cycle_attempts == 4


def test_an_opening_does_not_give_way_to_its_own_ending(general, receiver, clock, send):
    opening, ending = held(general, receiver, clock, send)
    clock.to(retries_from(general))
    due_again(opening, clock, 3)
    due_again(ending, clock, 1)
    Delivery.objects.filter(pk=ending.pk).update(
        ordering_key=opening.ordering_key, sequence=opening.sequence + 1
    )

    send(opening)

    assert opening.cycle_attempts == 4


# --- up again -------------------------------------------------------------------------


def test_once_one_is_accepted_the_others_are_sent(general, receiver, clock, send):
    held(general, receiver, clock, send, n=4)
    until = retries_from(general)
    asked = len(receiver.requests)
    receiver.answer(HOST, WELL)

    run_until_all_end(send, clock)

    assert set(Delivery.objects.values_list("status", flat=True)) == {"sent"}
    assert len(receiver.requests) == asked + 4
    assert retries_from(general) is None
    assert clock.now <= until + deliveries.MAX_DELAY


def test_a_wait_left_by_the_previous_release_is_five_minutes_at_most(
    general, receiver, clock, send
):
    """Its accepted attempt leaves the column as it was."""
    receiver.answer(HOST, asks_to_wait(3600), DOWN, WELL)
    send(made(general, "report:asked"))
    Destination.objects.filter(pk=general.pk).update(last_outcome=Observed.OK)
    latest = made(general, "report:latest")

    run_until_all_end(send, clock, latest)

    assert latest.status == DeliveryStatus.SENT
    assert clock.now <= START + deliveries.MAX_DELAY + timedelta(seconds=1)


def test_a_test_that_is_accepted_ends_the_wait(acme, general, receiver, clock, send):
    _, waiting = held(general, receiver, clock, send)
    receiver.answer(HOST, WELL)

    ping.run_ping(acme, general.pk, uuid.uuid4())
    Delivery.objects.filter(pk=waiting.pk).update(next_attempt_at=clock.now)
    send(waiting)

    assert waiting.status == DeliveryStatus.SENT


def test_a_refusal_for_good_makes_nobody_wait(general, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(400))
    refused = made(general, "report:refused")

    send(refused)

    assert (refused.status, retries_from(general)) == (DeliveryStatus.FAILED, None)
    assert general.last_outcome == Observed.FAILED


# --- the end of the window ---------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, status, reason",
    [
        (200, DeliveryStatus.SENT, ""),
        (503, DeliveryStatus.FAILED, Reason.RETRY_WINDOW_ENDED),
        (401, DeliveryStatus.FAILED, Reason.RECEIVER_AUTH_REFUSED),
    ],
)
def test_past_its_window_one_has_a_last_try_though_another_has_just_failed(
    general, receiver, clock, send, answer, status, reason
):
    _, waiting = held(general, receiver, clock, send)
    receiver.answer(HOST, httpx.Response(answer))
    Delivery.objects.filter(pk=waiting.pk).update(
        next_attempt_at=clock.now, cycle_started_at=clock.now - WINDOW
    )

    send(waiting)

    assert (waiting.status, waiting.reason, waiting.attempts) == (status, reason, 2)


def test_one_that_waits_comes_back_at_the_end_of_its_window(
    general, receiver, clock, send
):
    _, waiting = held(general, receiver, clock, send)
    ends = clock.now + timedelta(seconds=1)
    Delivery.objects.filter(pk=waiting.pk).update(
        next_attempt_at=clock.now, cycle_started_at=ends - WINDOW
    )

    send(waiting)

    assert waiting.next_attempt_at == ends < retries_from(general)


def ends_of(destination: Destination) -> dict[str, int]:
    of_it = Delivery.objects.filter(destination=destination).order_by()
    return dict(of_it.values_list("status").annotate(Count("pk")))


def test_after_a_wait_for_the_hour_one_failure_ends_one_delivery(
    general, receiver, clock, send, monkeypatch
):
    """20 fail in the first two minutes and wait an hour for the hour's attempts. Then
    the receiver, well by now, refuses once."""
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=60)
    )
    oncall = webhook("on-call", "oncall.example")
    answers = iter([DOWN])
    receiver.answer(
        HOST,
        lambda request: (
            DOWN if clock.now < START + timedelta(minutes=2) else next(answers, WELL)
        ),
    )
    failing = [made(general, f"report:{i}") for i in range(20)]
    for delivery in failing:
        send(delivery)
    for i in range(40):
        made(oncall, f"other:{i}")

    run_until_all_end(send, clock)

    assert ends_of(general) == {"sent": 19, "failed": 1}
    assert ends_of(oncall) == {"sent": 40}


def test_after_a_retry_after_one_failure_ends_one_delivery(
    general, receiver, clock, send
):
    """All were asked to wait 40 minutes, past their window."""
    answers = iter([DOWN])
    receiver.answer(
        HOST,
        lambda request: (
            asks_to_wait(2400)
            if clock.now < START + timedelta(minutes=1)
            else next(answers, WELL)
        ),
    )
    for i in range(20):
        made(general, f"report:{i}")

    run_until_all_end(send, clock)

    assert ends_of(general) == {"sent": 19, "failed": 1}


@pytest.mark.parametrize("refused_first", [True, False])
def test_messages_always_refused_lose_no_other(
    general, receiver, clock, send, refused_first
):
    """More of them than there are tries in a window. All fail in the first minute."""
    order = [i < 30 for i in range(40)]
    if not refused_first:
        random.Random(7).shuffle(order)
    keys = [f"{'bad' if bad else 'good'}:{i}" for i, bad in enumerate(order)]

    def answer(request: httpx.Request) -> httpx.Response:
        early = clock.now < START + timedelta(minutes=1)
        return DOWN if early or b"bad" in request.content else WELL

    receiver.answer(HOST, answer)
    for key in keys:
        only(notify([general], dedup_key=key, payload={"body": {"report": key}}))

    run_until_all_end(send, clock)

    good = Delivery.objects.filter(notification__dedup_key__startswith="good")
    assert set(good.values_list("status", flat=True)) == {DeliveryStatus.SENT}
    assert clock.now <= START + WINDOW + timedelta(minutes=1)


def test_past_its_window_one_is_still_sent_when_the_destination_is_up(
    general, receiver, clock, send
):
    group = held(general, receiver, clock, send)
    receiver.answer(HOST, WELL)
    clock.to(START + WINDOW + timedelta(minutes=1))

    for delivery in group:
        send(delivery)

    assert {d.status for d in group} == {DeliveryStatus.SENT}


def run_until_all_end(send, clock, last: Delivery | None = None) -> None:
    """Each delivery in the order it comes due, each claim 0.2 s after the last. Until
    `last` ends, or all."""
    waiting = Delivery.objects.filter(status__in=WAITING)
    while first := waiting.order_by("next_attempt_at", "pk").first():
        clock.to(max(clock.now + timedelta(seconds=0.2), first.next_attempt_at))
        send(first)
        if last is not None:
            last.refresh_from_db()
            if last.status not in WAITING:
                return


def test_a_group_that_is_never_accepted_ends_with_its_window(
    general, receiver, clock, send
):
    """A first and a last try each, and the shared ones between."""
    receiver.answer(HOST, DOWN)
    for i in range(10):
        made(general, f"report:{i}")

    run_until_all_end(send, clock)

    ended = Delivery.objects.values_list("status", "reason").distinct()
    assert list(ended) == [(DeliveryStatus.FAILED, Reason.RETRY_WINDOW_ENDED)]
    assert START + WINDOW <= clock.now <= START + WINDOW + timedelta(seconds=30)
    assert DeliveryAttempt.objects.count() < 40


@pytest.mark.parametrize("answer_s", [0, 5])
def test_a_lone_delivery_keeps_the_retry_policys_times(
    general, receiver, clock, send, monkeypatch, answer_s
):
    def slow(request: httpx.Request) -> httpx.Response:
        clock.advance(seconds=answer_s)
        return httpx.Response(503)

    receiver.answer(HOST, slow)
    own: list[datetime] = []
    policy = deliveries.next_attempt_at

    def noted(*args):
        own.append(policy(*args))
        return own[-1]

    monkeypatch.setattr(deliveries, "next_attempt_at", noted)
    delivery = made(general, "report:lone")
    tried_at = []
    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        tried_at.append(delivery.next_attempt_at)
        due(delivery, clock)
        send(delivery)

    assert tried_at == own[:-1]
    assert tried_at[-1] == START + WINDOW


# --- a receiver that says when ------------------------------------------------------------


def asks_to_wait(seconds: int) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": str(seconds)})


@pytest.mark.parametrize(
    "seconds, own", [(1200, timedelta(minutes=20)), (7200, timedelta(minutes=60))]
)
def test_a_retry_after_is_waited_for_by_its_own_delivery_only(
    general, receiver, clock, send, seconds, own
):
    held(general, receiver, clock, send)
    receiver.answer(HOST, asks_to_wait(seconds))
    asked = made(general, "report:new")

    send(asked)

    assert asked.next_attempt_at == clock.now + own
    assert retries_from(general) == clock.now + deliveries.MAX_DELAY


def test_the_others_follow_within_minutes_of_a_long_retry_after(
    general, receiver, clock, send
):
    receiver.answer(HOST, *[DOWN] * 10, asks_to_wait(3600), WELL)
    group = [made(general, f"report:{i}") for i in range(10)]

    run_until_all_end(send, clock)

    sent = Delivery.objects.filter(pk__in=[d.pk for d in group], status="sent")
    assert sent.filter(sent_at__lte=START + timedelta(minutes=6)).count() == 9
    assert sent.filter(sent_at__gte=START + timedelta(hours=1)).count() == 1


def test_a_shorter_retry_after_does_not_shorten_the_wait(
    general, receiver, clock, send
):
    held(general, receiver, clock, send)
    until = retries_from(general)
    receiver.answer(HOST, asks_to_wait(1))

    send(made(general, "report:new"))

    assert retries_from(general) == until


def test_a_wait_that_a_success_ended_is_not_joined_later(
    general, receiver, clock, send
):
    """Down for an hour by its Retry-After, up again, then failing anew."""
    receiver.answer(
        HOST, asks_to_wait(3600), WELL, httpx.Response(400), httpx.Response(503)
    )
    for n in range(3):
        send(made(general, f"report:{n}"))
    latest = made(general, "report:latest")

    send(latest)

    assert latest.next_attempt_at <= clock.now + deliveries.FIRST_DELAY


# --- what an admin changes ------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, waits",
    [
        ([{"url": "https://other.example/hook"}], False),
        ([{"status": "inactive"}, {"status": "active"}], False),
        ([{"name": "Pager"}], True),
    ],
)
def test_a_new_address_or_a_switch_on_ends_the_wait_and_a_new_name_does_not(
    general, receiver, clock, send, changes, waits
):
    held(general, receiver, clock, send)
    admin = client_of(person("admin@example.com"))

    for change in changes:
        answer = admin.patch(
            f"/destinations/{general.pk}/?confirm=true", change, format="json"
        )
        assert answer.status_code == 200, answer.json()

    assert (retries_from(general) is not None) is waits


def test_an_answer_of_the_old_address_holds_nothing_at_the_new_one(
    acme, general, receiver, clock
):
    receiver.answer(HOST, asks_to_wait(3600))
    claimed = deliveries.claim(acme, made(general, "report:1").pk)
    assert isinstance(claimed, deliveries.Claimed)
    result = deliveries.attempt(claimed)
    assert result is not None
    answer = client_of(person("admin@example.com")).patch(
        f"/destinations/{general.pk}/?confirm=true",
        {"url": "https://other.example/hook"},
        format="json",
    )
    assert answer.status_code == 200, answer.json()

    deliveries.record(claimed, *result)

    assert retries_from(general) is None


@pytest.mark.parametrize(
    "raised",
    [
        mail.MailLimitsBusy("the mail limits' lock was busy"),
        mail.MailOff("off"),
        mail.MailRateLimited(timedelta(minutes=1)),
    ],
)
def test_a_refusal_by_pulse_itself_makes_nobody_wait(
    acme, clock, send, monkeypatch, raised
):
    def refuse(*args, **kwargs):
        raise raised

    monkeypatch.setattr(mail, "send", refuse)
    mailbox = email_destination()
    delivery = only(worded([mailbox]))

    send(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    assert retries_from(mailbox) is None


# --- the whole ---------------------------------------------------------------------------------


def test_a_waiting_delivery_is_not_overdue(general, receiver, clock, send):
    _, waiting = held(general, receiver, clock, send)
    Delivery.objects.filter(pk=waiting.pk).update(next_attempt_at=clock.now)
    send(waiting)

    assert waiting.next_attempt_at > clock.now - DELIVERY_OVERDUE
    assert sweep.overdue_heads(clock.now) == []


def test_a_storm_at_a_receiver_down_for_twelve_minutes_loses_nothing(
    general, receiver, clock, send, monkeypatch
):
    """30 deliveries and 180 attempts an hour, for 100 and 600."""
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=180)
    )
    back = START + timedelta(minutes=12)
    receiver.answer(HOST, lambda request: DOWN if clock.now < back else WELL)
    for i in range(30):
        made(general, f"report:{i}")

    run_until_all_end(send, clock)

    assert set(Delivery.objects.values_list("status", flat=True)) == {"sent"}
    assert clock.now <= back + deliveries.MAX_DELAY
    assert DeliveryAttempt.objects.count() < 75
    healthy = made(webhook("on-call", "oncall.example"), "report:other")
    send(healthy)
    assert healthy.status == DeliveryStatus.SENT
