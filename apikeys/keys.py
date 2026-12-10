"""The format of an API key (docs/adr/0039): `pulse_key_`, 8 characters shown in
lists and logs, 32 secret ones, then a 6-character checksum of everything before it,
all base62. A typo or a truncated paste fails the checksum without a lookup."""

import hashlib
import re
import secrets
import zlib

PREFIX = "pulse_key_"
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
SHOWN_LENGTH = 8
SECRET_LENGTH = 32
CHECKSUM_LENGTH = 6
LENGTH = len(PREFIX) + SHOWN_LENGTH + SECRET_LENGTH + CHECKSUM_LENGTH
_FORMAT = re.compile(
    PREFIX + f"[0-9A-Za-z]{{{SHOWN_LENGTH + SECRET_LENGTH + CHECKSUM_LENGTH}}}"
)


def generate() -> str:
    body = PREFIX + "".join(
        secrets.choice(ALPHABET) for _ in range(SHOWN_LENGTH + SECRET_LENGTH)
    )
    return body + checksum(body)


def checksum(body: str) -> str:
    """The CRC32 of `body` in base62, most significant digit first, padded to 6
    characters (62**6 > 2**32)."""
    value = zlib.crc32(body.encode("ascii"))
    digits = ""
    while value:
        value, digit = divmod(value, len(ALPHABET))
        digits = ALPHABET[digit] + digits
    return digits.rjust(CHECKSUM_LENGTH, ALPHABET[0])


def is_well_formed(value: str) -> bool:
    return bool(_FORMAT.fullmatch(value)) and (
        checksum(value[:-CHECKSUM_LENGTH]) == value[-CHECKSUM_LENGTH:]
    )


def prefix_of(key: str) -> str:
    return key[len(PREFIX) : len(PREFIX) + SHOWN_LENGTH]


def hash_of(key: str) -> str:
    return hashlib.sha256(key.encode("ascii")).hexdigest()
