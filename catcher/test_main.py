"""Run inside the catcher container: docker compose run --rm catcher pytest -q"""

import hashlib
import hmac
import json
import os

import pytest

# Under `docker compose run` the real secret is already set; set one only if not.
SECRET = os.environ.setdefault("PULSE_WEBHOOK_SECRET", "test-secret").encode()
os.environ["CATCHER_DATA"] = "/tmp/catcher-test/catcher.json"

import main  # noqa: E402  (needs the env vars above)
from fastapi.testclient import TestClient  # noqa: E402
from main import SIGNATURE_HEADER, app, inboxes, received, seen  # noqa: E402

client = TestClient(app)
BODY = json.dumps({"event": "incident.opened", "monitor": "flaky"}).encode()


def sign(body: bytes, secret: bytes = SECRET) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def empty_inbox():
    received.clear()
    seen.clear()
    inboxes.clear()
    main.DATA.unlink(missing_ok=True)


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


# --- inboxes: one per webhook destination ---------------------------------------------

HOOK_SECRET = "whsec_first"
NEXT_SECRET = "whsec_second"


def hook(name: str, body: bytes = BODY, secret: str = HOOK_SECRET, **headers: str):
    signed = {SIGNATURE_HEADER: sign(body, secret.encode()), **headers}
    return client.post(f"/hooks/{name}", content=body, headers=signed)


def inbox(name: str = "acme-general", *secrets: str) -> None:
    answer = client.put(
        f"/inboxes/{name}", json={"secrets": list(secrets) or [HOOK_SECRET]}
    )
    assert answer.status_code == 200


def test_an_unknown_inbox_is_404():
    assert hook("nobody").status_code == 404


def test_an_inbox_takes_a_delivery_signed_with_its_secret_only():
    inbox()

    assert hook("acme-general", secret="whsec_other").status_code == 401
    answer = hook("acme-general", **{"webhook-id": "d-1"})

    assert (answer.status_code, answer.json()) == (
        200,
        {"stored": True, "duplicate": False},
    )
    (stored,) = client.get("/?inbox=acme-general").json()
    assert (stored["inbox"], stored["body"]) == ("acme-general", json.loads(BODY))


def test_either_of_two_secrets_is_taken():
    inbox("acme-general", HOOK_SECRET, NEXT_SECRET)

    assert hook("acme-general", secret=HOOK_SECRET).status_code == 200
    assert hook("acme-general", secret=NEXT_SECRET).status_code == 200


def test_a_repeated_webhook_id_is_answered_200_and_stored_once():
    inbox()

    hook("acme-general", **{"webhook-id": "d-1"})
    again = hook("acme-general", **{"webhook-id": "d-1"})

    assert (again.status_code, again.json()) == (
        200,
        {"stored": False, "duplicate": True},
    )
    assert len(client.get("/").json()) == 1


def test_without_a_webhook_id_every_delivery_is_stored():
    inbox()

    hook("acme-general")
    hook("acme-general")

    assert len(client.get("/").json()) == 2


def test_an_inbox_answers_the_status_it_was_given_and_stores_nothing_then():
    inbox()
    client.post("/inboxes/acme-general/answer", json={"status": 503})

    failing = hook("acme-general", **{"webhook-id": "d-1"})
    client.post("/inboxes/acme-general/answer", json={"status": 200})
    back = hook("acme-general", **{"webhook-id": "d-1"})

    assert (failing.status_code, back.status_code) == (503, 200)
    assert back.json()["stored"] is True


def test_each_inbox_lists_its_own():
    inbox("acme-general")
    inbox("globex-general")
    hook("acme-general")
    hook("globex-general")

    assert [i["inbox"] for i in client.get("/?inbox=globex-general").json()] == [
        "globex-general"
    ]
    assert len(client.get("/").json()) == 2


def test_inboxes_and_the_ids_they_saw_survive_a_restart():
    inbox()
    hook("acme-general", **{"webhook-id": "d-1"})

    inboxes.clear()
    main.load()

    assert hook("acme-general", **{"webhook-id": "d-1"}).json()["duplicate"] is True
    assert not main.DATA.with_suffix(".partial").exists()


def test_an_inbox_takes_one_or_two_secrets():
    for secrets in ([], ["a", "b", "c"]):
        answer = client.put("/inboxes/x", json={"secrets": secrets})
        assert answer.status_code == 422


SLACK = "/slack/services/TACME/BOPS/acmeops"


def test_a_slack_message_is_stored_under_its_token_and_answered_ok():
    response = client.post(SLACK, json={"text": "shop is down"})

    assert (response.status_code, response.text) == (200, "ok")
    (item,) = client.get("/?inbox=slack-acmeops").json()
    assert item["body"] == {"text": "shop is down"}


def test_a_slack_inbox_answers_the_status_it_was_given_with_slacks_word():
    client.post(SLACK, json={"text": "first"})
    client.post("/inboxes/slack-acmeops/answer", json={"status": 404})

    response = client.post(SLACK, json={"text": "second"})

    assert (response.status_code, response.text) == (404, "no_service")
    assert [i["body"]["text"] for i in client.get("/?inbox=slack-acmeops").json()] == [
        "first"
    ]


def test_answering_for_a_slack_inbox_before_its_first_message_works():
    client.post("/inboxes/slack-acmeops/answer", json={"status": 429})

    response = client.post(SLACK, json={"text": "x"})

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
