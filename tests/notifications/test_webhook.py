"""What a webhook receives: the version and the ids in every body (docs/adr/0054)."""

import json
from datetime import timedelta

import httpx
import pytest

from notifications.models import Delivery, DeliveryStatus, Destination
from tests.notifications.conftest import (
    START,
    due,
    notify,
    webhook,
)

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.test"


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


@pytest.fixture
def an_hour_apart(hook, receiver, clock, send) -> list[httpx.Request]:
    """Both requests of a delivery refused once, with an hour to wait."""
    receiver.answer(
        HOST, httpx.Response(503, headers={"Retry-After": "3600"}), httpx.Response(200)
    )
    delivery: Delivery = notify([hook]).deliveries.get()
    send(delivery)
    due(delivery, clock)
    assert clock.now == START + timedelta(hours=1)
    send(delivery)
    assert delivery.status == DeliveryStatus.SENT
    requests: list[httpx.Request] = receiver.to(HOST)
    return requests


def test_the_ids_are_the_same_on_every_attempt_and_the_number_counts_them(
    an_hour_apart,
):
    delivery = Delivery.objects.get()
    first, second = (json.loads(r.content) for r in an_hour_apart)

    assert first == {
        "version": 1,
        "event_id": str(delivery.notification.public_id),
        "event": "report.ready",
        "organization_id": first["organization_id"],
        "organization": "acme",
        "occurred_at": START.isoformat(),
        "delivery_id": str(delivery.public_id),
        "attempt": 1,
        "report": 7,
    }
    assert second == first | {"attempt": 2}
    assert [r.headers["webhook-id"] for r in an_hour_apart] == [
        first["delivery_id"],
        first["delivery_id"],
    ]


def test_a_producers_field_never_replaces_one_of_pulses_own(
    hook, receiver, clock, send
):
    delivery = notify(
        [hook], payload={"body": {"version": 9, "delivery_id": "x", "report": 7}}
    ).deliveries.get()

    send(delivery)

    (request,) = receiver.to(HOST)
    body = json.loads(request.content)
    assert (body["version"], body["delivery_id"], body["report"]) == (
        1,
        str(delivery.public_id),
        7,
    )


def test_the_body_is_compact_json_with_sorted_keys(hook, receiver, clock, send):
    send(notify([hook]).deliveries.get())

    (request,) = receiver.to(HOST)
    assert (
        request.content
        == json.dumps(
            json.loads(request.content), sort_keys=True, separators=(",", ":")
        ).encode()
    )
