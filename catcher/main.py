"""catcher: Pulse's alert inbox. It stands in for a customer's receiver.

    PUT  /inboxes/<name>         register an inbox: {"secrets": ["whsec_..."]}, one
                                 or two (a secret being replaced, and its successor)
    POST /hooks/<name>           a webhook destination's delivery: 404 for an unknown
                                 inbox, 401 unless signed with one of its secrets; a
                                 webhook-id already stored is answered 200
                                 {"duplicate": true} and not stored again
    POST /inboxes/<name>/answer  {"status": 200|500|503}: what the inbox answers
                                 after verifying, to make a receiver fail on purpose
    POST /slack/services/<team>/<channel>/<token>
                                 a Slack destination's message, stored in the inbox
                                 slack-<token>: "ok", or the status set for that
                                 inbox with Slack's word for it (429: Retry-After 30)
    POST /webhook                Pulse's single alert URL, until alerts go to
                                 destinations: signed with PULSE_WEBHOOK_SECRET;
                                 an organization's alert_id already stored is
                                 answered 200 and not stored again
    GET  /                       everything received, newest first; ?inbox=<name>
                                 for one inbox

Inboxes and the webhook-ids each has seen are kept in a JSON file
(CATCHER_DATA, on the catcher-data volume), so a restart keeps them.

Pulse signs the exact bytes it sends with HMAC-SHA256 over a shared secret
(PULSE_WEBHOOK_SECRET) and puts the hex digest in X-Pulse-Signature. The catcher
recomputes it over the raw body it received, so any change in transit, or a sender
without the secret, is rejected before anything is stored.
"""

import hashlib
import hmac
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

SECRET = os.environ["PULSE_WEBHOOK_SECRET"].encode()
SIGNATURE_HEADER = "X-Pulse-Signature"
ID_HEADER = "webhook-id"
DATA = Path(os.environ.get("CATCHER_DATA", "/data/catcher.json"))

app = FastAPI(title="catcher")
received: list[dict[str, Any]] = []
seen: set[tuple[str, int]] = set()
# name -> {"secrets": [...], "status": 200, "seen": [webhook-id, ...]}
inboxes: dict[str, dict[str, Any]] = {}


# What Slack answers, as a word in the body, for each refusal the inbox can be set to.
SLACK_WORDS = {
    400: "invalid_payload",
    403: "invalid_token",
    404: "no_service",
    410: "channel_is_archived",
    429: "rate_limited",
}


class InboxIn(BaseModel):
    secrets: list[str] = Field(min_length=1, max_length=2)


class AnswerIn(BaseModel):
    status: int = Field(ge=200, le=599)


def load() -> None:
    inboxes.clear()
    if DATA.exists():
        inboxes.update(json.loads(DATA.read_text())["inboxes"])


def save() -> None:
    """Written whole to a file beside it, then renamed over it: a crash never leaves
    half a file."""
    DATA.parent.mkdir(parents=True, exist_ok=True)
    partial = DATA.with_suffix(".partial")
    partial.write_text(json.dumps({"inboxes": inboxes}))
    partial.replace(DATA)


load()


def signature_of(body: bytes) -> str:
    return hmac.new(SECRET, body, hashlib.sha256).hexdigest()


def repeat_key(payload: Any) -> tuple[str, int] | None:
    """What tells a repeat: each organization counts its alerts from 1, so the
    alert_id alone does not. None, and the payload is stored every time."""
    if not isinstance(payload, dict):
        return None
    organization_id, alert_id = payload.get("organization_id"), payload.get("alert_id")
    # bool is a kind of int in Python, and true is no alert id.
    if not isinstance(organization_id, str) or type(alert_id) is not int:
        return None
    try:
        return str(uuid.UUID(organization_id)), alert_id
    except ValueError:
        return None


@app.post("/webhook")
async def webhook(request: Request) -> dict[str, int | bool]:
    body = (
        await request.body()
    )  # the raw bytes: what was signed, not a re-serialisation
    expected = signature_of(body)
    given = request.headers.get(SIGNATURE_HEADER, "")
    # compare_digest takes the same time whether the first or last byte differs,
    # so an attacker can't guess the signature one character at a time.
    if not hmac.compare_digest(expected, given):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload: Any = json.loads(body)
    except ValueError:
        payload = body.decode(errors="replace")
    key = repeat_key(payload)
    if key is not None:
        if key in seen:
            # 200, not 409: any other answer would make Pulse retry again.
            return {"stored": len(received), "duplicate": True}
        seen.add(key)
    received.insert(
        0,
        {
            "received_at": datetime.now(UTC).isoformat(),
            "headers": dict(request.headers),
            "body": payload,
        },
    )
    return {"stored": len(received), "duplicate": False}


def inbox_named(name: str) -> dict[str, Any]:
    found = inboxes.get(name)
    if found is None:
        raise HTTPException(status_code=404, detail="no such inbox")
    return found


@app.put("/inboxes/{name}")
def register(name: str, given: InboxIn) -> dict[str, str]:
    inbox = inboxes.setdefault(name, {"status": 200, "seen": []})
    inbox["secrets"] = given.secrets
    save()
    return {"inbox": name}


def slack_inbox(name: str) -> dict[str, Any]:
    """A Slack inbox needs no secret: made by its first message or answer."""
    return inboxes.setdefault(name, {"status": 200, "seen": [], "secrets": []})


@app.post("/inboxes/{name}/answer")
def answer_with(name: str, given: AnswerIn) -> dict[str, int]:
    inbox = slack_inbox(name) if name.startswith("slack-") else inbox_named(name)
    inbox["status"] = given.status
    save()
    return {"status": given.status}


@app.post("/hooks/{name}")
async def hook(name: str, request: Request, response: Response) -> dict[str, Any]:
    inbox = inbox_named(name)
    body = await request.body()
    given = request.headers.get(SIGNATURE_HEADER, "")
    if not any(
        hmac.compare_digest(
            hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), given
        )
        for secret in inbox["secrets"]
    ):
        raise HTTPException(status_code=401, detail="bad signature")
    if inbox["status"] != 200:
        response.status_code = inbox["status"]
        return {"stored": False}
    delivery_id = request.headers.get(ID_HEADER)
    if delivery_id is not None:
        if delivery_id in inbox["seen"]:
            return {"stored": False, "duplicate": True}
        inbox["seen"].append(delivery_id)
        save()
    try:
        payload: Any = json.loads(body)
    except ValueError:
        payload = body.decode(errors="replace")
    received.insert(
        0,
        {
            "inbox": name,
            "received_at": datetime.now(UTC).isoformat(),
            "headers": dict(request.headers),
            "body": payload,
        },
    )
    return {"stored": True, "duplicate": False}


@app.post("/slack/services/{team}/{channel}/{token}")
async def slack(team: str, channel: str, token: str, request: Request) -> Response:
    name = f"slack-{token}"
    inbox = slack_inbox(name)
    status = inbox["status"]
    if status != 200:
        headers = {"Retry-After": "30"} if status == 429 else None
        return PlainTextResponse(
            SLACK_WORDS.get(status, "error"), status_code=status, headers=headers
        )
    body = await request.body()
    try:
        payload: Any = json.loads(body)
    except ValueError:
        payload = body.decode(errors="replace")
    received.insert(
        0,
        {
            "inbox": name,
            "received_at": datetime.now(UTC).isoformat(),
            "headers": dict(request.headers),
            "body": payload,
        },
    )
    save()
    return PlainTextResponse("ok")


@app.get("/")
def index(inbox: str | None = None) -> list[dict[str, Any]]:
    if inbox is None:
        return received
    return [item for item in received if item.get("inbox") == inbox]
