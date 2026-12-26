"""What a webhook receives (docs/adr/0054, "Signed time and version"): the version and
the ids in every body, the signature over the time and the body, and the README's
receiver, which checks them."""

import json
import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from notifications.models import Delivery, DeliveryStatus, Destination
from tests.notifications.conftest import (
    START,
    due,
    notify,
    secret_of,
    verifies,
    webhook,
)

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.test"
README = Path(__file__).resolve().parents[2] / "README.md"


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


def test_each_attempt_is_signed_with_its_own_time(hook, an_hour_apart):
    first, second = an_hour_apart

    assert [int(r.headers["X-Pulse-Timestamp"]) for r in (first, second)] == [
        int(START.timestamp()),
        int(START.timestamp()) + 3600,
    ]
    assert verifies(first, secret_of(hook)) and verifies(second, secret_of(hook))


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


def test_an_attempts_time_is_part_of_what_is_signed(hook, receiver, clock, send):
    send(notify([hook]).deliveries.get())
    (request,) = receiver.to(HOST)
    assert verifies(request, secret_of(hook))

    request.headers["X-Pulse-Timestamp"] = str(int(START.timestamp()) + 1)

    assert not verifies(request, secret_of(hook))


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


# --- the receiver guide's sample ----------------------------------------------------


Receive = Callable[[Any, bytes, str], dict[str, Any]]


@pytest.fixture
def sample(monkeypatch, clock) -> Receive:
    """The README's receiver, run as it is printed, its clock the test's."""
    (code,) = re.findall(
        r"```python\n(import hashlib\n.*?)```", README.read_text(), re.S
    )
    names: dict[str, Any] = {}
    exec(code, names)
    monkeypatch.setattr("time.time", lambda: clock.now.timestamp())
    received: Receive = names["received"]
    return received


@pytest.fixture
def request_sent(hook, receiver, clock, send) -> httpx.Request:
    send(notify([hook]).deliveries.get())
    (request,) = receiver.to(HOST)
    assert isinstance(request, httpx.Request)
    return request


@pytest.mark.parametrize("seconds", [-299, 0, 299])
def test_the_guides_receiver_takes_an_alert_within_the_window(
    hook, sample, request_sent, clock, seconds
):
    clock.advance(seconds=seconds)

    alert = sample(request_sent.headers, request_sent.content, secret_of(hook))

    assert alert["report"] == 7


@pytest.mark.parametrize("seconds", [-301, 301])
def test_the_guides_receiver_refuses_one_outside_the_window(
    hook, sample, request_sent, clock, seconds
):
    clock.advance(seconds=seconds)

    with pytest.raises(ValueError, match="stale timestamp"):
        sample(request_sent.headers, request_sent.content, secret_of(hook))


def test_the_guides_receiver_refuses_what_pulse_did_not_sign(
    hook, sample, request_sent
):
    headers, body, secret = (
        request_sent.headers,
        request_sent.content,
        secret_of(hook),
    )
    for changed in (
        (headers, body + b" ", secret),
        (headers, body, "whsec_another"),
        ({**headers, "x-pulse-timestamp": "1"}, body, secret),
        ({}, body, secret),
    ):
        with pytest.raises(ValueError, match="bad signature"):
            sample(*changed)


def test_the_guides_receiver_takes_any_of_several_signatures(
    hook, sample, request_sent
):
    headers = httpx.Headers(request_sent.headers)
    headers["X-Pulse-Signature"] = f"v1={'0' * 64},{headers['X-Pulse-Signature']}"

    assert sample(headers, request_sent.content, secret_of(hook))["report"] == 7
