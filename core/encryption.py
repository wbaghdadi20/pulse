"""Secrets kept at rest in the database, sealed with PULSE_SECRETS_KEY.

Bytes in, bytes out: a caller seals what it chooses (a destination its JSON
credentials) and never sees Fernet. While a key change is under way
PULSE_SECRETS_KEY_PREVIOUS still opens the old tokens, and `reseal` moves one to
the current key. Why Fernet, and what one key means: docs/adr/0046-destinations.md
"""

import hashlib
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.apps import apps
from django.conf import settings
from django.db.models import Model

NO_KEY_OPENS_IT = "no configured key opens this token"


@dataclass(frozen=True)
class Sealed:
    token: bytes
    key_id: str


@dataclass(frozen=True)
class EncryptedColumns:
    """A token's column and its key id's. A model that stores tokens declares one of
    these for each, as `ENCRYPTED: ClassVar[tuple[EncryptedColumns, ...]]`;
    reencrypt_secrets and check_secrets find every model that does."""

    ciphertext: str
    key_id: str


@dataclass(frozen=True)
class EncryptedModels:
    shared: list[type[Model]]
    tenant: list[type[Model]]


def encrypted_columns(model: type[Model]) -> tuple[EncryptedColumns, ...]:
    """Empty for a model that stores no token."""
    declared: tuple[EncryptedColumns, ...] = getattr(model, "ENCRYPTED", ())
    return declared


def encrypted_models() -> EncryptedModels:
    """Every installed model that declares ENCRYPTED, by where its table is: public
    for a shared app's, each organization's schema for a tenant app's."""
    found = EncryptedModels(shared=[], tenant=[])
    for model in apps.get_models():
        if not encrypted_columns(model):
            continue
        if model._meta.app_config.name in settings.TENANT_APPS:
            found.tenant.append(model)
        else:
            found.shared.append(model)
    return found


class CannotDecrypt(Exception):
    """No configured key opens the token. Never carries the token itself."""


def key_id_of(key: str) -> str:
    """Names a key without revealing it: the first 8 hex characters of its SHA-256."""
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def current_key_id() -> str:
    return key_id_of(settings.PULSE_SECRETS_KEY)


def seal(plaintext: bytes) -> Sealed:
    return Sealed(token=_keys().encrypt(plaintext), key_id=current_key_id())


def unseal(token: bytes) -> bytes:
    try:
        return _keys().decrypt(token)
    except InvalidToken:
        raise CannotDecrypt(NO_KEY_OPENS_IT) from None


def reseal(token: bytes) -> Sealed:
    """The same secret, sealed with the current key."""
    try:
        return Sealed(token=_keys().rotate(token), key_id=current_key_id())
    except InvalidToken:
        raise CannotDecrypt(NO_KEY_OPENS_IT) from None


def _keys() -> MultiFernet:
    """Read on every call: building it is two base64 decodes, and a test or a
    restart that changes the keys needs no cache cleared."""
    keys = [settings.PULSE_SECRETS_KEY, settings.PULSE_SECRETS_KEY_PREVIOUS]
    return MultiFernet([Fernet(key) for key in keys if key])
