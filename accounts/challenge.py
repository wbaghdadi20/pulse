"""The login challenge of an account with a second factor: what /login answers
after the right password, and /login/mfa takes with a code. Kept in the default
cache (Redis) for 5 minutes, under its SHA-256; the code step spends it once
(docs/adr/0056-mfa.md, D4)."""

import hashlib
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.core.cache import cache
from django.utils.crypto import salted_hmac
from redis.exceptions import RedisError

from core.errors import UnavailableError

from .models import User

LIFETIME_S = 300


@dataclass(frozen=True)
class Pending:
    """A login waiting for its code: whose, the password it was made with (an HMAC
    of the hash, so a reset since makes it dead), the factor it was made for (so a
    factor removed or replaced since makes it dead), and the recovery proof claimed
    with it, if any."""

    user_id: int
    password_mark: str
    factor_id: int
    proof_id: int | None


def issue(user: User, factor_id: int, proof_id: int | None) -> str:
    challenge = secrets.token_urlsafe(32)
    with _redis():
        cache.set(
            _key(challenge),
            {
                "user_id": user.pk,
                "password_mark": password_mark(user),
                "factor_id": factor_id,
                "proof_id": proof_id,
            },
            timeout=LIFETIME_S,
        )
    return challenge


def pending(challenge: str) -> Pending | None:
    """The login the challenge stands for while it lives, None otherwise."""
    with _redis():
        stored = cache.get(_key(challenge))
    if not isinstance(stored, dict):
        return None
    return Pending(
        stored["user_id"],
        stored["password_mark"],
        stored["factor_id"],
        stored["proof_id"],
    )


def spend(challenge: str) -> bool:
    """Whether this call ended the challenge: of two right codes sent with it at
    once, one gets True."""
    with _redis():
        return bool(cache.delete(_key(challenge)))


def password_mark(user: User) -> str:
    return salted_hmac(
        "accounts.mfa-challenge", user.password, algorithm="sha256"
    ).hexdigest()


def _key(challenge: str) -> str:
    return f"mfa-challenge:{hashlib.sha256(challenge.encode()).hexdigest()}"


@contextmanager
def _redis() -> Iterator[None]:
    try:
        yield
    except RedisError as exc:
        raise UnavailableError(
            "Logins with a second factor cannot be completed right now; try again "
            "shortly.",
            5,
        ) from exc
