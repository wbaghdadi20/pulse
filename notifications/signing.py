"""How a webhook's request is signed: in the Standard Webhooks format, so a receiver can
check it with a library of that name, and refuse a captured request sent again later.
Why: docs/adr/0074."""

import base64
import hashlib
import hmac
from collections.abc import Iterable
from datetime import datetime

from .secrets import signing_key

ID_HEADER = "webhook-id"
TIMESTAMP_HEADER = "webhook-timestamp"
SIGNATURE_HEADER = "webhook-signature"


def signed_headers(
    secrets: Iterable[str], message_id: str, body: bytes, signed_at: datetime
) -> dict[str, str]:
    """A signature per secret, separated by spaces: a receiver accepts any that matches.
    Neither the id nor the time may hold a dot, which separates what is signed."""
    timestamp = str(int(signed_at.timestamp()))
    signed = f"{message_id}.{timestamp}.".encode() + body
    return {
        ID_HEADER: message_id,
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: " ".join(_signature(secret, signed) for secret in secrets),
    }


def _signature(secret: str, signed: bytes) -> str:
    digest = hmac.new(signing_key(secret), signed, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(digest).decode()}"
