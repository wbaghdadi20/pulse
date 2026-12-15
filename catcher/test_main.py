"""Run inside the catcher container: docker compose run --rm catcher pytest -q"""

import hashlib
import hmac
import json
import os

import pytest

os.environ["CATCHER_DATA"] = "/tmp/catcher-test/catcher.json"

import main  # noqa: E402  (needs CATCHER_DATA above)
from fastapi.testclient import TestClient  # noqa: E402
from main import SIGNATURE_HEADER, app, inboxes, received  # noqa: E402

client = TestClient(app)
BODY = json.dumps({"event": "incident.opened", "monitor": "flaky"}).encode()


def sign(body: bytes, secret: bytes) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def empty_inbox():
    received.clear()
    inboxes.clear()
    main.DATA.unlink(missing_ok=True)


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


def test_a_missing_signature_is_rejected():
    inbox()

    answer = client.post("/hooks/acme-general", content=BODY)

    assert answer.status_code == 401


def test_a_body_changed_after_signing_is_rejected():
    inbox()
    signed = {SIGNATURE_HEADER: sign(BODY, HOOK_SECRET.encode())}

    tampered = BODY.replace(b"flaky", b"shop")
    answer = client.post("/hooks/acme-general", content=tampered, headers=signed)

    assert answer.status_code == 401
    assert client.get("/").json() == []


def test_newest_delivery_comes_first():
    inbox()
    for n in (1, 2):
        hook("acme-general", json.dumps({"n": n}).encode())

    assert [item["body"]["n"] for item in client.get("/").json()] == [2, 1]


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
