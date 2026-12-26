"""How a webhook's request is signed: the time together with the body, so a receiver
can refuse a captured request sent again later. Why: docs/adr/0054."""

import hashlib
import hmac
from datetime import datetime

TIMESTAMP_HEADER = "X-Pulse-Timestamp"
SIGNATURE_HEADER = "X-Pulse-Signature"


def signed_headers(secret: str, body: bytes, signed_at: datetime) -> dict[str, str]:
    """`v1` is the hex HMAC-SHA256 of `<unix seconds>.<body>`. The signature header is
    a comma-separated list: a receiver accepts any `v1` value that matches."""
    timestamp = str(int(signed_at.timestamp()))
    digest = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return {TIMESTAMP_HEADER: timestamp, SIGNATURE_HEADER: f"v1={digest}"}
