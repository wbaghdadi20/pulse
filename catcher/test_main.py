"""Run inside the catcher container: docker compose run --rm catcher pytest -q"""

import hashlib
import hmac
import json
import os

import pytest

# Under `docker compose run` the real secret is already set; set one only if not.
SECRET = os.environ.setdefault("PULSE_WEBHOOK_SECRET", "test-secret").encode()

from fastapi.testclient import TestClient  # noqa: E402  (needs the env var above)
from main import SIGNATURE_HEADER, app, received, seen  # noqa: E402

client = TestClient(app)
BODY = json.dumps({"event": "incident.opened", "monitor": "flaky"}).encode()


def sign(body: bytes, secret: bytes = SECRET) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def empty_inbox():
    received.clear()
    seen.clear()


def deliver(payload: dict[str, object]):
    body = json.dumps(payload).encode()
    return client.post("/webhook", content=body, headers={SIGNATURE_HEADER: sign(body)})


def test_a_correctly_signed_alert_is_stored():
    response = client.post(
        "/webhook", content=BODY, headers={SIGNATURE_HEADER: sign(BODY)}
    )

    assert response.status_code == 200
    assert client.get("/").json()[0]["body"] == json.loads(BODY)


def test_a_wrong_signature_is_rejected_with_401_and_not_stored():
    wrong = sign(BODY, secret=b"someone-else")
    response = client.post("/webhook", content=BODY, headers={SIGNATURE_HEADER: wrong})

    assert response.status_code == 401
    assert client.get("/").json() == []


def test_a_missing_signature_is_rejected():
    assert client.post("/webhook", content=BODY).status_code == 401


def test_a_body_changed_after_signing_is_rejected():
    tampered = BODY.replace(b"flaky", b"shop")
    response = client.post(
        "/webhook", content=tampered, headers={SIGNATURE_HEADER: sign(BODY)}
    )

    assert response.status_code == 401


def test_newest_alert_comes_first():
    for i in (1, 2):
        body = json.dumps({"n": i}).encode()
        client.post("/webhook", content=body, headers={SIGNATURE_HEADER: sign(body)})

    assert [item["body"]["n"] for item in client.get("/").json()] == [2, 1]


# A repeat is the same alert of the same organization: each counts its alerts from 1.
# Organizations are told apart by organization_id; their slugs can be given again.

ACME = "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07"
GLOBEX = "7d3e1a90-2b4c-4f6e-8a1d-5c9b0e2f4a63"


def test_an_alert_delivered_twice_is_stored_once_and_answered_200_both_times():
    alert = {
        "organization_id": ACME,
        "organization": "acme",
        "alert_id": 1,
        "event": "incident.opened",
    }
    first = deliver(alert)
    second = deliver(alert)

    assert first.status_code == second.status_code == 200
    assert first.json() == {"stored": 1, "duplicate": False}
    assert second.json() == {"stored": 1, "duplicate": True}
    assert len(client.get("/").json()) == 1


def test_alerts_with_different_ids_are_both_stored():
    deliver({"organization_id": ACME, "alert_id": 1, "event": "incident.opened"})
    deliver({"organization_id": ACME, "alert_id": 2, "event": "incident.resolved"})

    assert len(client.get("/").json()) == 2


def test_equal_alert_ids_of_two_organizations_are_both_stored():
    for organization_id in (ACME, GLOBEX):
        for alert_id in (1, 2):
            answer = deliver({"organization_id": organization_id, "alert_id": alert_id})
            assert answer.json()["duplicate"] is False

    stored = [item["body"] for item in client.get("/").json()]
    assert sorted((b["organization_id"], b["alert_id"]) for b in stored) == [
        (ACME, 1),
        (ACME, 2),
        (GLOBEX, 1),
        (GLOBEX, 2),
    ]


def test_two_organizations_with_one_slug_are_told_apart_by_their_ids():
    """The slug of a purged organization can be given to another one."""
    for organization_id in (ACME, GLOBEX):
        answer = deliver(
            {"organization_id": organization_id, "organization": "acme", "alert_id": 1}
        )
        assert answer.json()["duplicate"] is False


def test_the_same_id_written_in_capitals_is_the_same_organization():
    deliver({"organization_id": ACME, "alert_id": 1})

    assert deliver({"organization_id": ACME.upper(), "alert_id": 1}).json() == {
        "stored": 1,
        "duplicate": True,
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"event": "incident.opened"},
        {"alert_id": 1, "event": "incident.opened"},
        {"organization": "acme", "alert_id": 1},
        {"organization_id": ACME, "event": "incident.opened"},
        {"organization_id": ACME, "alert_id": "1"},
        {"organization_id": ACME, "alert_id": True},
        {"organization_id": 17, "alert_id": 1},
        {"organization_id": "acme", "alert_id": 1},
        {"organization_id": True, "alert_id": 1},
    ],
    ids=[
        "neither",
        "no-organization",
        "slug-only",
        "no-alert-id",
        "id-text",
        "id-bool",
        "org-int",
        "org-slug",
        "org-bool",
    ],
)
def test_a_body_without_an_organization_id_and_an_integer_alert_id_is_stored_every_time(
    payload,
):
    deliver(payload)
    second = deliver(payload)

    assert second.json() == {"stored": 2, "duplicate": False}


def test_a_body_that_is_not_an_object_is_stored_every_time():
    for _ in range(2):
        body = b"[1, 2]"
        client.post("/webhook", content=body, headers={SIGNATURE_HEADER: sign(body)})

    assert len(client.get("/").json()) == 2


def test_a_rejected_delivery_does_not_use_up_its_alert_id():
    alert = {"organization_id": ACME, "alert_id": 1}
    body = json.dumps(alert).encode()
    wrong = sign(body, secret=b"someone-else")
    client.post("/webhook", content=body, headers={SIGNATURE_HEADER: wrong})

    assert deliver(alert).json() == {"stored": 1, "duplicate": False}
