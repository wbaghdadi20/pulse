"""catcher: Pulse's alert inbox. It stands in for a customer's receiver.

    PUT  /inboxes/<name>         register an inbox: {"secrets": ["whsec_..."]}, one
                                 or two (a secret being replaced, and its successor)
    POST /hooks/<name>           a webhook destination's delivery: 404 for an unknown
                                 inbox, 401 unless signed with one of its secrets
                                 and within the replay window; a delivery already
                                 stored is answered 200 {"duplicate": true} and not
                                 stored again
    POST /inboxes/<name>/answer  {"status": 200|500|503}: what the inbox answers
                                 after verifying, to make a receiver fail on purpose
    POST /slack/services/<team>/<channel>/<token>
                                 a Slack destination's message, stored in the inbox
                                 slack-<token>: "ok", or the status set for that
                                 inbox with Slack's word for it (429: Retry-After 30)
    GET  /                       everything received, newest first; ?inbox=<name>
                                 for one inbox

Inboxes and the delivery ids each has seen are kept in a JSON file
(CATCHER_DATA, on the catcher-data volume), so a restart keeps them.

Pulse signs `<X-Pulse-Timestamp>.<body>`, the exact bytes it sends, with HMAC-SHA256
and the destination's secret, and puts `v1=<hex>` in X-Pulse-Signature. The catcher
recomputes it over what it received with each secret of the inbox, then refuses a
timestamp more than CATCHER_REPLAY_WINDOW_S (300) from its clock, so a change in
transit, a sender without the secret or a request replayed later is rejected before
anything is stored.

CATCHER_BODY_SIGNATURES=1 also takes the signature of releases before 0.3, the bare
hex digest of the body: the release drill runs the previous release against this
catcher (.github/compat_drill.sh).
"""

import hashlib
import hmac
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

TIMESTAMP_HEADER = "X-Pulse-Timestamp"
SIGNATURE_HEADER = "X-Pulse-Signature"
ID_HEADER = "webhook-id"
REPLAY_WINDOW_S = int(os.environ.get("CATCHER_REPLAY_WINDOW_S", "300"))
BODY_SIGNATURES = os.environ.get("CATCHER_BODY_SIGNATURES") == "1"
DATA = Path(os.environ.get("CATCHER_DATA", "/data/catcher.json"))

app = FastAPI(title="catcher")
received: list[dict[str, Any]] = []
# name -> {"secrets": [...], "status": 200, "seen": [delivery id, ...]}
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


def signed_by(secrets: list[str], signed: bytes, given: list[str]) -> bool:
    """Whether any of the hex digests given is one secret's over the bytes signed."""
    return any(
        hmac.compare_digest(
            hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest().encode(),
            digest.encode(),
        )
        for secret in secrets
        for digest in given
    )


def verify(secrets: list[str], request: Request, body: bytes) -> None:
    timestamp = request.headers.get(TIMESTAMP_HEADER, "")
    given = request.headers.get(SIGNATURE_HEADER, "")
    if BODY_SIGNATURES and "=" not in given and signed_by(secrets, body, [given]):
        return
    v1 = [
        value.strip().removeprefix("v1=")
        for value in given.split(",")
        if value.strip().startswith("v1=")
    ]
    if not signed_by(secrets, timestamp.encode() + b"." + body, v1):
        raise HTTPException(status_code=401, detail="bad signature")
    if (
        not re.fullmatch(r"[0-9]{1,12}", timestamp)
        or abs(time.time() - int(timestamp)) > REPLAY_WINDOW_S
    ):
        raise HTTPException(status_code=401, detail="stale timestamp")


def delivery_id_of(request: Request, payload: Any) -> str | None:
    """The signed body's own id; the header, which nothing signs, only for a body
    without one."""
    if isinstance(payload, dict) and "delivery_id" in payload:
        return str(payload["delivery_id"])
    return request.headers.get(ID_HEADER)


@app.post("/hooks/{name}")
async def hook(name: str, request: Request, response: Response) -> dict[str, Any]:
    inbox = inbox_named(name)
    body = await request.body()
    verify(inbox["secrets"], request, body)
    if inbox["status"] != 200:
        response.status_code = inbox["status"]
        return {"stored": False}
    try:
        payload: Any = json.loads(body)
    except ValueError:
        payload = body.decode(errors="replace")
    delivery_id = delivery_id_of(request, payload)
    if delivery_id is not None:
        if delivery_id in inbox["seen"]:
            return {"stored": False, "duplicate": True}
        inbox["seen"].append(delivery_id)
        save()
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
