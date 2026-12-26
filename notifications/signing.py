"""How a webhook's request is signed: the time together with the body, so a receiver
can refuse a captured request sent again later. Why: docs/adr/0054."""

import hashlib
import hmac
from collections.abc import Iterable
from datetime import datetime

TIMESTAMP_HEADER = "X-Pulse-Timestamp"
SIGNATURE_HEADER = "X-Pulse-Signature"


def signed_headers(
    secrets: Iterable[str], body: bytes, signed_at: datetime
) -> dict[str, str]:
    """A `v1` value per secret: the hex HMAC-SHA256 of `<unix seconds>.<body>`. The
    signature header is a comma-separated list: a receiver accepts any that matches."""
    timestamp = str(int(signed_at.timestamp()))
    signed = f"{timestamp}.".encode() + body
    digests = [
        hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        for secret in secrets
    ]
    return {
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: ",".join(f"v1={digest}" for digest in digests),
    }
