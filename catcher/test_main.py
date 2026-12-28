"""Run inside the catcher container: docker compose run --rm catcher pytest -q"""

import base64
import hashlib
import hmac
import json
import os

import pytest

os.environ["CATCHER_DATA"] = "/tmp/catcher-test/catcher.json"

import main  # noqa: E402  (needs CATCHER_DATA above)
from fastapi.testclient import TestClient  # noqa: E402
from main import (  # noqa: E402
    BODY_SIGNATURE_HEADER,
    ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    app,
    inboxes,
    received,
)

client = TestClient(app)
BODY = json.dumps({"event": "incident.opened", "monitor": "flaky"}).encode()
NOW = 1_800_000_000


def signature(
    body: bytes, secret: str, message_id: str = "d-1", timestamp: object = NOW
) -> str:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{message_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.digest(key, signed, "sha256")).decode()


def signed_headers(
    body: bytes, secret: str, message_id: str = "d-1", timestamp: object = NOW
) -> dict[str, str]:
    return {
        ID_HEADER: message_id,
        TIMESTAMP_HEADER: str(timestamp),
        SIGNATURE_HEADER: signature(body, secret, message_id, timestamp),
    }


@pytest.fixture(autouse=True)
def empty_inbox():
    received.clear()
    inboxes.clear()
    main.DATA.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> list[float]:
    """The catcher's clock: [seconds]; move it by assigning."""
    now = [float(NOW)]
    monkeypatch.setattr(main.time, "time", lambda: now[0])
    return now


# --- inboxes: one per webhook destination ---------------------------------------------

HOOK_SECRET = "whsec_" + base64.b64encode(b"the first inbox's test secret 32").decode()
NEXT_SECRET = "whsec_" + base64.b64encode(b"its successor, a test secret too").decode()
OTHER_SECRET = "whsec_" + base64.b64encode(b"nobody's: another test secret...").decode()


def hook(
    name: str,
    body: bytes = BODY,
    secret: str = HOOK_SECRET,
    message_id: str = "d-1",
    **headers: str,
):
    signed = signed_headers(body, secret, message_id) | headers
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

    assert hook("acme-general", secret=OTHER_SECRET).status_code == 401
    answer = hook("acme-general")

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

    hook("acme-general")
    again = hook("acme-general")

    assert (again.status_code, again.json()) == (
        200,
        {"stored": False, "duplicate": True},
    )
    assert len(client.get("/").json()) == 1


def test_a_captured_delivery_under_another_id_is_refused():
    inbox()
    hook("acme-general")

    replayed = hook("acme-general", **{ID_HEADER: "d-2"})

    assert refusal(replayed) == (401, "bad signature")
    assert len(client.get("/").json()) == 1


def test_a_delivery_without_an_id_is_refused():
    inbox()

    assert refusal(hook("acme-general", message_id="")) == (401, "bad signature")


def test_a_secret_in_url_safe_base64_without_padding_is_the_same_secret():
    key = bytes([0xFB, 0xFF] * 16)
    inbox("acme-general", "whsec_" + base64.urlsafe_b64encode(key).decode().rstrip("="))

    standard = "whsec_" + base64.b64encode(key).decode()

    assert hook("acme-general", secret=standard).status_code == 200


@pytest.mark.parametrize(
    "secret", ["an operator's own words", "whsec_", "whsec_abcde", "whsec_caf\u00e9"]
)
def test_an_inbox_whose_secret_is_no_base64_refuses_every_delivery(secret):
    inbox("acme-general", secret)

    assert refusal(hook("acme-general")) == (401, "bad signature")


def test_an_inbox_answers_the_status_it_was_given_and_stores_nothing_then():
    inbox()
    client.post("/inboxes/acme-general/answer", json={"status": 503})

    failing = hook("acme-general")
    client.post("/inboxes/acme-general/answer", json={"status": 200})
    back = hook("acme-general")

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
    hook("acme-general")

    inboxes.clear()
    main.load()

    assert hook("acme-general").json()["duplicate"] is True
    assert not main.DATA.with_suffix(".partial").exists()


def test_a_missing_signature_is_rejected():
    inbox()

    answer = client.post("/hooks/acme-general", content=BODY)

    assert answer.status_code == 401


def test_a_body_changed_after_signing_is_rejected():
    inbox()
    signed = signed_headers(BODY, HOOK_SECRET)

    tampered = BODY.replace(b"flaky", b"shop")
    answer = client.post("/hooks/acme-general", content=tampered, headers=signed)

    assert answer.status_code == 401
    assert client.get("/").json() == []


def refusal(answer) -> tuple[int, str]:
    return answer.status_code, answer.json()["detail"]


@pytest.mark.parametrize("seconds", [-300, -299, 299, 300])
def test_a_timestamp_within_the_window_is_taken(clock, seconds):
    inbox()
    clock[0] += seconds

    assert hook("acme-general").json()["stored"] is True


@pytest.mark.parametrize("seconds", [-301, 301])
def test_a_captured_request_sent_outside_the_window_is_stale(clock, seconds):
    inbox()
    clock[0] += seconds

    assert refusal(hook("acme-general")) == (401, "stale timestamp")
    assert client.get("/").json() == []
    assert inboxes["acme-general"]["seen"] == []


def test_a_captured_request_with_a_new_timestamp_and_its_old_signature_is_refused(
    clock,
):
    inbox()
    clock[0] += 3600

    answer = hook("acme-general", **{TIMESTAMP_HEADER: str(NOW + 3600)})

    assert refusal(answer) == (401, "bad signature")


def test_a_retry_an_hour_later_signed_again_is_taken(clock):
    inbox()
    clock[0] += 3600

    answer = client.post(
        "/hooks/acme-general",
        content=BODY,
        headers=signed_headers(BODY, HOOK_SECRET, timestamp=NOW + 3600),
    )

    assert answer.json()["stored"] is True


@pytest.mark.parametrize("timestamp", ["", "soon", "1.8e9", "-1", "9" * 5000])
def test_a_signed_timestamp_that_is_no_time_is_stale(timestamp):
    inbox()

    answer = client.post(
        "/hooks/acme-general",
        content=BODY,
        headers=signed_headers(BODY, HOOK_SECRET, timestamp=timestamp),
    )

    assert refusal(answer) == (401, "stale timestamp")


def test_any_signature_of_the_list_may_match():
    inbox()
    given = f"v1a,abc {signature(BODY, OTHER_SECRET)} {signature(BODY, HOOK_SECRET)}"

    assert hook("acme-general", **{SIGNATURE_HEADER: given}).status_code == 200


def body_alone(secret: str) -> str:
    return hmac.new(secret.encode(), BODY, hashlib.sha256).hexdigest()


@pytest.mark.parametrize(
    "given",
    [
        body_alone(HOOK_SECRET),
        signature(BODY, HOOK_SECRET).removeprefix("v1,"),
        signature(BODY, HOOK_SECRET).replace("v1,", "v2a,"),
        "v1,",
        "v1,\u00e9".encode("latin-1"),
    ],
)
def test_only_a_v1_signature_over_the_id_the_time_and_the_body_counts(given):
    inbox()

    answer = hook("acme-general", **{SIGNATURE_HEADER: given})

    assert refusal(answer) == (401, "bad signature")


def previous_release(secret: str):
    """As v0.2.0 sends: no id, no time, the body's digest."""
    headers = {BODY_SIGNATURE_HEADER: body_alone(secret)}
    return client.post("/hooks/acme-general", content=BODY, headers=headers)


def test_a_signature_over_the_body_alone_is_refused():
    inbox()

    assert refusal(previous_release(HOOK_SECRET)) == (401, "bad signature")


def test_the_release_drills_catcher_also_takes_the_previous_releases_signature(
    monkeypatch,
):
    monkeypatch.setattr(main, "BODY_SIGNATURES", True)
    inbox()

    assert previous_release(HOOK_SECRET).json()["stored"] is True
    assert previous_release(HOOK_SECRET).json()["stored"] is True
    assert previous_release(OTHER_SECRET).status_code == 401
    assert hook("acme-general").status_code == 200


def test_newest_delivery_comes_first():
    inbox()
    for n in (1, 2):
        hook("acme-general", json.dumps({"n": n}).encode(), message_id=f"d-{n}")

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
