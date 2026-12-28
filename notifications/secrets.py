"""A destination's credentials: its URL and, for a webhook, the secret it signs
with, sealed with core.encryption. Imported as `destination_secrets` where the
standard library's `secrets` is in the same module."""

import base64
import json
import secrets
from typing import Any

from core import encryption

from .models import Destination

SECRET_PREFIX = "whsec_"


def generate() -> str:
    """A webhook's signing secret as Standard Webhooks writes it: 32 random bytes, in
    base64 with its padding (docs/adr/0074)."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def signing_key(secret: str) -> bytes:
    """The bytes a secret's text stands for. Pulse first wrote them in URL-safe base64
    without padding, and those secrets still sign (docs/adr/0074)."""
    text = secret.removeprefix(SECRET_PREFIX).replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def seal_credentials(destination: Destination, credentials: dict[str, Any]) -> None:
    """Set the token and its key id on the instance; the caller saves it."""
    sealed = encryption.seal(json.dumps(credentials).encode())
    destination.credentials_ciphertext = sealed.token
    destination.key_id = sealed.key_id


def credentials_of(destination: Destination) -> dict[str, Any] | None:
    """None for a type without credentials (email). Raises
    encryption.CannotDecrypt when no configured key opens them."""
    if destination.credentials_ciphertext is None:
        return None
    credentials: dict[str, Any] = json.loads(
        encryption.unseal(bytes(destination.credentials_ciphertext))
    )
    return credentials
