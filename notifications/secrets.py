"""A destination's credentials: its URL and, for a webhook, the secret it signs
with, sealed with core.encryption. Imported as `destination_secrets` where the
standard library's `secrets` is in the same module."""

import json
import secrets
from typing import Any

from core import encryption

from .models import Destination

SECRET_PREFIX = "whsec_"


def generate() -> str:
    """A webhook's signing secret: 32 random bytes, in URL-safe base64."""
    return SECRET_PREFIX + secrets.token_urlsafe(32)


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
