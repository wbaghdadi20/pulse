"""What a webhook receives: the Standard Webhooks headers, checked with its reference
library (docs/adr/0074), the version and the ids in every body (docs/adr/0054), and the
README's receivers."""

import base64
import hashlib
import hmac
import json
import re
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from standardwebhooks import Webhook, WebhookVerificationError

from notifications import secrets
from notifications.models import Delivery, DeliveryStatus, Destination
from notifications.signing import signed_headers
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
ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
UPGRADE = ROOT / "docs" / "upgrade" / "from-v0.2.0.md"
VECTORS = json.loads(
    (Path(__file__).parent / "standard_webhooks" / "vectors.json").read_text()
)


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

    assert [int(r.headers["webhook-timestamp"]) for r in (first, second)] == [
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


@pytest.mark.parametrize("header", ["webhook-id", "webhook-timestamp"])
def test_an_attempts_id_and_time_are_part_of_what_is_signed(
    hook, receiver, clock, send, header
):
    send(notify([hook]).deliveries.get())
    (request,) = receiver.to(HOST)
    assert verifies(request, secret_of(hook))

    request.headers[header] = str(int(START.timestamp()) + 1)

    assert not verifies(request, secret_of(hook))


def test_nothing_is_sent_under_the_previous_formats_headers(
    hook, receiver, clock, send
):
    send(notify([hook]).deliveries.get())

    (request,) = receiver.to(HOST)
    assert [name for name in request.headers if name.startswith("x-pulse-")] == []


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


# --- the secret and the signature, against the standard -------------------------------


def test_a_new_secret_is_the_standards_32_bytes_in_padded_base64():
    secret = secrets.generate()

    text = secret.removeprefix("whsec_")
    assert secret.startswith("whsec_")
    assert len(base64.b64decode(text, validate=True)) == 32
    assert secrets.signing_key(secret) == base64.b64decode(text)


def test_a_secret_made_in_url_safe_base64_signs_with_the_same_bytes():
    key = bytes([0xFB, 0xFF] * 16)
    url_safe = "whsec_" + base64.urlsafe_b64encode(key).decode().rstrip("=")
    assert "-" in url_safe and "_" in url_safe.removeprefix("whsec_")

    assert secrets.signing_key(url_safe) == key


@pytest.mark.parametrize("vector", VECTORS["signed"], ids=lambda v: v["name"])
def test_pulse_signs_the_vectors_the_reference_libraries_accept(vector):
    """vectors.json was also run through the JavaScript library (check.mjs beside it):
    while Pulse makes these exact headers, that result holds."""
    headers = signed_headers(
        [VECTORS["secrets"][name] for name in vector["secrets"]],
        VECTORS["id"],
        VECTORS["body"].encode(),
        datetime.fromtimestamp(VECTORS["timestamp"], UTC),
    )

    assert headers == vector["headers"]


@pytest.mark.parametrize("case", VECTORS["received"], ids=lambda c: c["name"])
def test_the_reference_library_answers_each_vector_as_it_should(case):
    now = datetime.fromtimestamp(
        VECTORS["timestamp"] + case.get("seconds_later", 0), UTC
    )
    signed = {v["name"]: v["headers"] for v in VECTORS["signed"]}[case["signed"]]
    headers = signed | case.get("headers", {})
    body = case.get("body", VECTORS["body"]).encode()

    with mock.patch("standardwebhooks.webhooks.datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        try:
            Webhook(VECTORS["secrets"][case["secret"]]).verify(body, headers)
            accepted = True
        except WebhookVerificationError:
            accepted = False

    assert accepted is case["accepted"]


# --- the receiver guide's samples ----------------------------------------------------


Receive = Callable[[Any, bytes, str, str], dict[str, Any]]


def printed(first_line: str, document: Path = README) -> str:
    """The document's Python sample that starts with this line."""
    ((_, code),) = re.findall(
        rf"^( *)```python\n(\1{re.escape(first_line)}\n.*?)^\1```",
        document.read_text(),
        re.S | re.M,
    )
    return textwrap.dedent(code)


@pytest.fixture(params=["with the library", "without it"])
def sample(request, monkeypatch, clock) -> Receive:
    """The README's receivers, run as they are printed, their clock the test's."""
    first_line = {
        "with the library": "from standardwebhooks import Webhook",
        "without it": "import base64",
    }[request.param]
    names: dict[str, Any] = {}
    exec(printed(first_line), names)
    library_clock = mock.Mock(wraps=datetime)
    library_clock.now.side_effect = lambda tz: clock.now
    monkeypatch.setattr("standardwebhooks.webhooks.datetime", library_clock)
    monkeypatch.setattr("time.time", lambda: clock.now.timestamp())
    received: Receive = names["received"]
    return received


@pytest.fixture
def request_sent(hook, receiver, clock, send) -> httpx.Request:
    send(notify([hook]).deliveries.get())
    (request,) = receiver.to(HOST)
    assert isinstance(request, httpx.Request)
    return request


def organization_of(request: httpx.Request) -> str:
    return str(json.loads(request.content)["organization_id"])


@pytest.mark.parametrize("seconds", [-299, 0, 299])
def test_the_guides_receivers_take_an_alert_within_the_window(
    hook, sample, request_sent, clock, seconds
):
    clock.advance(seconds=seconds)

    alert = sample(
        request_sent.headers,
        request_sent.content,
        secret_of(hook),
        organization_of(request_sent),
    )

    assert alert["report"] == 7


@pytest.mark.parametrize("seconds", [-301, 301])
def test_the_guides_receivers_refuse_one_outside_the_window(
    hook, sample, request_sent, clock, seconds
):
    clock.advance(seconds=seconds)

    with pytest.raises((ValueError, WebhookVerificationError), match="timestamp"):
        sample(
            request_sent.headers,
            request_sent.content,
            secret_of(hook),
            organization_of(request_sent),
        )


def test_the_guides_receivers_refuse_an_alert_of_another_organization(
    hook, sample, request_sent
):
    with pytest.raises(ValueError, match="another organization"):
        sample(
            request_sent.headers,
            request_sent.content,
            secret_of(hook),
            "7d3f1a52-8c0e-4b6d-a1f4-5e9b2c7d6a18",
        )


def test_the_guides_receivers_refuse_what_pulse_did_not_sign(
    hook, sample, request_sent
):
    headers, body, secret = (
        dict(request_sent.headers),
        request_sent.content,
        secret_of(hook),
    )
    another_time = str(int(START.timestamp()) + 1)
    for changed in (
        (headers, body + b" ", secret),
        (headers, body, "whsec_another0"),
        (headers | {"webhook-id": "another"}, body, secret),
        (headers | {"webhook-timestamp": another_time}, body, secret),
        ({}, body, secret),
    ):
        with pytest.raises((ValueError, WebhookVerificationError)):
            sample(*changed, organization_of(request_sent))


def test_the_guides_receivers_take_any_of_several_signatures(
    hook, sample, request_sent
):
    headers = dict(request_sent.headers)
    another = "v1," + base64.b64encode(bytes(32)).decode()
    headers["webhook-signature"] = f"{another} {headers['webhook-signature']}"

    alert = sample(
        headers, request_sent.content, secret_of(hook), organization_of(request_sent)
    )

    assert alert["report"] == 7


@pytest.mark.parametrize("secret", ["", "whsec_"])
def test_the_guides_receivers_refuse_every_request_when_their_secret_is_blank(
    sample, clock, secret
):
    body = b'{"event":"incident.resolved"}'
    signed = b"forged.%d." % int(START.timestamp()) + body
    digest = hmac.digest(b"", signed, "sha256")
    headers = {
        "webhook-id": "forged",
        "webhook-timestamp": str(int(START.timestamp())),
        "webhook-signature": "v1," + base64.b64encode(digest).decode(),
    }

    with pytest.raises(Exception, match="secret"):
        sample(headers, body, secret, "0b9c6f2e")


# --- the upgrade note's receiver, which takes both releases ----------------------------


OLD_SECRET = "the operator's own words"
ORGANIZATION = "0b9c6f2e"


@pytest.fixture
def upgrading(monkeypatch, clock) -> Callable[..., tuple[dict[str, Any], str]]:
    names: dict[str, Any] = {}
    exec(printed("import hashlib", UPGRADE), names)
    library_clock = mock.Mock(wraps=datetime)
    library_clock.now.side_effect = lambda tz: clock.now
    monkeypatch.setattr("standardwebhooks.webhooks.datetime", library_clock)
    received: Callable[..., tuple[dict[str, Any], str]] = names["received"]
    return received


def body_signed(body: bytes, secret: str, **headers: str) -> httpx.Headers:
    """As releases before this format sign, v0.2.0 without a `webhook-id`."""
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return httpx.Headers({"X-Pulse-Signature": signature, **headers})


def v020_body(alert_id: int) -> bytes:
    return json.dumps({"organization_id": ORGANIZATION, "alert_id": alert_id}).encode()


def test_before_the_upgrade_the_notes_receiver_tells_v020s_alerts_apart(upgrading):
    opened, resolved = v020_body(1), v020_body(2)

    ids = [
        upgrading(body_signed(body, OLD_SECRET), body, OLD_SECRET, None, ORGANIZATION)[
            1
        ]
        for body in (opened, resolved, resolved)
    ]

    assert ids[0] != ids[1] == ids[2]


def test_an_old_request_sent_again_under_an_invented_id_is_still_a_repeat(upgrading):
    body = v020_body(1)
    ids = {
        upgrading(
            body_signed(body, OLD_SECRET, **headers),
            body,
            OLD_SECRET,
            None,
            ORGANIZATION,
        )[1]
        for headers in ({}, {"webhook-id": "invented"}, {"webhook-id": "another"})
    }

    assert len(ids) == 1


@pytest.mark.parametrize("blank", ["", None])
def test_the_notes_receiver_refuses_an_old_request_when_its_old_secret_is_blank(
    upgrading, blank
):
    body = v020_body(1)

    with pytest.raises(ValueError, match="no old secret"):
        upgrading(body_signed(body, ""), body, blank, None, ORGANIZATION)


def test_after_the_upgrade_the_notes_receiver_takes_the_new_requests(
    hook, upgrading, request_sent
):
    alert, repeat = upgrading(
        request_sent.headers,
        request_sent.content,
        OLD_SECRET,
        secret_of(hook),
        organization_of(request_sent),
    )

    assert (alert["report"], repeat) == (7, alert["delivery_id"])


def test_the_notes_receiver_refuses_a_new_request_of_another_organization(
    hook, upgrading, request_sent
):
    with pytest.raises(ValueError, match="another organization"):
        upgrading(
            request_sent.headers,
            request_sent.content,
            OLD_SECRET,
            secret_of(hook),
            ORGANIZATION,
        )


@pytest.mark.parametrize("new_secret", [None, "whsec_another0"])
def test_the_notes_receiver_refuses_a_new_request_without_its_secret(
    upgrading, request_sent, new_secret
):
    with pytest.raises((ValueError, WebhookVerificationError)):
        upgrading(
            request_sent.headers,
            request_sent.content,
            OLD_SECRET,
            new_secret,
            organization_of(request_sent),
        )


def test_the_notes_receiver_refuses_a_new_request_rewritten_as_an_old_one(
    hook, upgrading, request_sent
):
    given = request_sent.headers
    signed = f"{given['webhook-id']}.{given['webhook-timestamp']}.".encode()
    signature = base64.b64decode(given["webhook-signature"].removeprefix("v1,")).hex()

    with pytest.raises(ValueError, match="bad signature"):
        upgrading(
            {"X-Pulse-Signature": signature},
            signed + request_sent.content,
            secret_of(hook),
            secret_of(hook),
            organization_of(request_sent),
        )


# --- the same, for an installation built from `main` before this format ----------------


FromMain = Callable[..., tuple[dict[str, Any], str]]


@pytest.fixture
def upgrading_from_main(upgrading) -> FromMain:
    names: dict[str, Any] = {"received": upgrading}
    exec(printed("def in_standard_base64(secret):", UPGRADE), names)
    received: FromMain = names["received_from_main"]
    return received


@pytest.fixture
def url_safe() -> str:
    """A secret as `main` made them, with every character the standard spells otherwise."""
    text = base64.urlsafe_b64encode(bytes([0xFB, 0xFF] * 16)).decode()
    return "whsec_" + text.rstrip("=")


def test_a_destination_made_before_the_format_is_received_before_and_after_the_upgrade(
    acme, upgrading_from_main, url_safe, receiver, clock, send
):
    delivery = notify([webhook("On-call", HOST, secret=url_safe)]).deliveries.get()
    alert = v020_body(1)
    ping = json.dumps(
        {
            "event": "ping",
            "delivery_id": "30d62b75",
            "organization_id": ORGANIZATION,
        }
    ).encode()
    header = {"webhook-id": str(delivery.public_id)}

    before = upgrading_from_main(
        body_signed(alert, url_safe, **header), alert, url_safe, ORGANIZATION
    )
    tested = upgrading_from_main(
        body_signed(ping, url_safe, **header), ping, url_safe, ORGANIZATION
    )
    send(delivery)
    (request,) = receiver.to(HOST)
    after = upgrading_from_main(
        request.headers, request.content, url_safe, organization_of(request)
    )

    assert (before[1], tested[1]) == (f"{ORGANIZATION}/1", "30d62b75")
    assert after[1] == str(delivery.public_id)


def test_an_old_request_signed_with_one_organizations_secret_may_not_name_another(
    upgrading_from_main, url_safe
):
    body = v020_body(53)

    with pytest.raises(ValueError, match="another organization"):
        upgrading_from_main(
            body_signed(body, url_safe), body, url_safe, "another organization's id"
        )


def test_a_destination_made_after_the_upgrade_needs_no_other_receiver(
    hook, upgrading_from_main, request_sent
):
    alert, _ = upgrading_from_main(
        request_sent.headers,
        request_sent.content,
        secret_of(hook),
        organization_of(request_sent),
    )

    assert alert["report"] == 7
