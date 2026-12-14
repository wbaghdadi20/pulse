"""Sealing secrets at rest with PULSE_SECRETS_KEY, and opening them with it or the
previous key while a key change is under way."""

import hashlib

import pytest
from cryptography.fernet import Fernet

from core import encryption

KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()


@pytest.fixture
def keys(settings):
    def use(current: str, previous: str = "") -> None:
        settings.PULSE_SECRETS_KEY = current
        settings.PULSE_SECRETS_KEY_PREVIOUS = previous

    return use


def test_a_sealed_value_opens_to_what_was_sealed(keys):
    keys(KEY_A)

    sealed = encryption.seal(b"https://hooks.example.com/T0/abc123secret")

    assert b"abc123secret" not in sealed.token
    assert (
        encryption.unseal(sealed.token) == b"https://hooks.example.com/T0/abc123secret"
    )


def test_the_key_id_is_the_first_8_hex_of_the_keys_sha256(keys):
    keys(KEY_A)

    assert encryption.key_id_of(KEY_A) == hashlib.sha256(KEY_A.encode()).hexdigest()[:8]
    assert encryption.current_key_id() == encryption.key_id_of(KEY_A)
    assert encryption.seal(b"x").key_id == encryption.key_id_of(KEY_A)


def test_a_token_of_the_previous_key_opens_while_it_is_configured(keys):
    keys(KEY_A)
    sealed = encryption.seal(b"secret")
    keys(KEY_B, previous=KEY_A)

    assert encryption.unseal(sealed.token) == b"secret"
    assert encryption.seal(b"new").key_id == encryption.key_id_of(KEY_B)


def test_a_token_no_configured_key_opens_cannot_be_decrypted(keys):
    keys(KEY_A)
    sealed = encryption.seal(b"secret")
    keys(KEY_B)

    with pytest.raises(encryption.CannotDecrypt) as raised:
        encryption.unseal(sealed.token)

    assert sealed.token.decode() not in str(raised.value)
    assert sealed.token.decode() not in repr(raised.value)


def test_a_damaged_token_cannot_be_decrypted(keys):
    keys(KEY_A)

    with pytest.raises(encryption.CannotDecrypt):
        encryption.unseal(b"not-a-token")


def test_reseal_moves_a_token_to_the_current_key(keys):
    keys(KEY_A)
    old = encryption.seal(b"secret")
    keys(KEY_B, previous=KEY_A)

    new = encryption.reseal(old.token)
    keys(KEY_B)

    assert new.key_id == encryption.key_id_of(KEY_B)
    assert encryption.unseal(new.token) == b"secret"


def test_reseal_of_a_token_no_key_opens_cannot_be_decrypted(keys):
    keys(KEY_A)
    old = encryption.seal(b"secret")
    keys(KEY_B)

    with pytest.raises(encryption.CannotDecrypt):
        encryption.reseal(old.token)


def test_the_keys_are_read_on_every_call(keys):
    keys(KEY_A)
    first = encryption.seal(b"x").key_id
    keys(KEY_B)

    assert encryption.seal(b"x").key_id != first
