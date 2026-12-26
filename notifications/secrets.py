"""A destination's credentials: its URL and, for a webhook, the secret it signs
with, sealed with core.encryption. Imported as `destination_secrets` where the
standard library's `secrets` is in the same module."""

import base64
import json
import logging
import secrets
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from core import encryption

from .models import Destination

log = logging.getLogger(__name__)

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


def seal_previous(destination: Destination, secret: str, valid_until: datetime) -> None:
    """Set the replaced secret on the instance; the caller saves it."""
    sealed = encryption.seal(secret.encode())
    destination.previous_secret_ciphertext = sealed.token
    destination.previous_key_id = sealed.key_id
    destination.previous_secret_valid_until = valid_until


def clear_previous(destination: Destination) -> None:
    destination.previous_secret_ciphertext = None
    destination.previous_key_id = ""
    destination.previous_secret_valid_until = None


def signing_secrets(
    destination: Destination, credentials: Mapping[str, str], at: datetime
) -> list[str]:
    """What a webhook's request is signed with at that time: its secret, then the one
    it replaced until that one's end, whether or not the sweep has erased it. A
    previous secret no key opens is left out: the receiver may have switched."""
    current = [credentials["secret"]]
    until = destination.previous_secret_valid_until
    if until is None or at >= until:
        return current
    try:
        return [*current, *_previous(destination)]
    except encryption.CannotDecrypt:
        log.error(
            "previous_secret_unreadable: destination %s",
            destination.pk,
            extra={"destination_id": destination.pk},
        )
        return current


def signed_with_destroyed(used: Destination, current: Destination) -> bool:
    """Whether the secret of `used`, the row an attempt was signed from, is gone from
    the row as it is now: rotated away while the attempt was in flight."""
    if used.secret_created_at == current.secret_created_at:
        return False
    try:
        signed, kept = credentials_of(used), credentials_of(current)
        if signed is None or kept is None:
            return False
        return signed["secret"] not in [kept["secret"], *_previous(current)]
    except encryption.CannotDecrypt:
        return False


def _previous(destination: Destination) -> list[str]:
    token = destination.previous_secret_ciphertext
    return [] if token is None else [encryption.unseal(bytes(token)).decode()]
