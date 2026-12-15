"""A destination's health: what Pulse saw the last time it used it, written by every
recorded delivery attempt and every ping (notifications.deliveries.observed), shown
on every answer about the destination."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from notifications import deliveries
from notifications.models import AttemptOutcome, Delivery, Destination, Reason
from notifications.strategies import Outcome
from tests.notifications.conftest import START, due, notify, webhook

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.example"
UNTESTED = {"state": "untested", "since": None, "observed_at": None, "reason": None}


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


def made(destination: Destination, n: int = 1) -> Delivery:
    (delivery,) = notify([destination], dedup_key=f"report:{n}").deliveries.all()
    assert isinstance(delivery, Delivery)
    return delivery


def health(api, destination: Destination) -> dict[str, Any]:
    shown: dict[str, Any] = api.get(f"/destinations/{destination.pk}/").json()["health"]
    return shown


def at(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def test_a_destination_never_used_is_untested(api, hook):
    assert health(api, hook) == UNTESTED
    assert api.get("/destinations/").json()["results"][0]["health"] == UNTESTED


def test_health_follows_each_recorded_attempt(api, hook, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(503), httpx.Response(200))
    delivery = made(hook)

    send(delivery)
    failing = health(api, hook)
    due(delivery, clock)
    send(delivery)

    assert failing == {
        "state": "failing",
        "since": at(START),
        "observed_at": at(START),
        "reason": "503",
    }
    assert health(api, hook) == {
        "state": "working",
        "since": at(clock.now),
        "observed_at": at(clock.now),
        "reason": None,
    }


def test_a_final_failure_gives_its_reason_code(api, hook, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(410))

    send(made(hook))

    assert health(api, hook)["reason"] == Reason.RECEIVER_REFUSED


def test_since_stays_while_the_state_repeats_and_observed_at_moves(
    api, hook, receiver, clock, send
):
    receiver.answer(HOST, httpx.Response(503))
    delivery = made(hook)
    send(delivery)
    due(delivery, clock)
    send(delivery)

    shown = health(api, hook)

    assert shown["since"] == at(START)
    assert shown["observed_at"] == at(clock.now)
    assert clock.now > START


def test_an_older_outcome_never_replaces_a_newer_one(api, hook):
    newer = datetime(2026, 12, 14, 10, 5, tzinfo=UTC)
    deliveries.observed(hook.pk, Outcome(AttemptOutcome.SENT, status_code=200), newer)

    deliveries.observed(
        hook.pk,
        Outcome(AttemptOutcome.ERROR, error="timeout"),
        newer - timedelta(minutes=1),
    )

    assert health(api, hook) == {
        "state": "working",
        "since": at(newer),
        "observed_at": at(newer),
        "reason": None,
    }


def test_a_takeover_says_nothing_of_the_receiver(
    api, acme, hook, receiver, clock, send
):
    delivery = made(hook)
    taken = deliveries.claim(acme, delivery.pk)
    assert isinstance(taken, deliveries.Claimed)
    clock.advance(minutes=5)

    send(delivery)

    delivery.refresh_from_db()
    assert delivery.attempts == 2
    assert health(api, hook)["observed_at"] == at(clock.now)
    assert deliveries.record(taken, Outcome(AttemptOutcome.ERROR, error="x"), 5) is None
    assert health(api, hook)["state"] == "working"


def test_a_claim_that_ends_a_delivery_without_an_attempt_writes_nothing(
    api, hook, receiver, clock, send
):
    delivery = made(hook)
    clock.to(START + timedelta(hours=48))

    send(delivery)

    assert health(api, hook) == UNTESTED
