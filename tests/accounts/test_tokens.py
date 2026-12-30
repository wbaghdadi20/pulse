"""Access tokens: what verify() accepts is exactly what issue() made, until it expires.
Refresh tokens: random, and kept as their sha256."""

import hashlib
import uuid
from datetime import timedelta

import jwt
import pytest
from django.utils import timezone

from accounts import tokens

SESSION = uuid.UUID("6f1c1b8e-3d1e-4c55-9a52-2b8f6a1e9d10")
CLAIMS = tokens.Claims(7, SESSION, 1_700_000_000, "password")
URL_SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def forged(settings, **overrides) -> str:
    """A token signed with the real secret, so only the claims under test are wrong."""
    now = timezone.now()
    claims = {
        "sub": "7",
        "sid": str(SESSION),
        "auth_time": 1_700_000_000,
        "via": "password",
        "iat": now,
        "exp": now + timedelta(minutes=5),
        **overrides,
    }
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, settings.PULSE_JWT_SECRET, algorithm=tokens.ALGORITHM)


def test_a_token_names_the_user_its_session_and_how_it_was_obtained():
    assert tokens.verify(tokens.issue(CLAIMS)) == CLAIMS


def test_a_token_from_a_refresh_says_so():
    from_refresh = tokens.Claims(7, SESSION, 1_700_000_000, "refresh")

    assert tokens.verify(tokens.issue(from_refresh)).via == "refresh"


def test_a_token_carries_exactly_its_claims(settings):
    payload = jwt.decode(
        tokens.issue(CLAIMS), settings.PULSE_JWT_SECRET, algorithms=[tokens.ALGORITHM]
    )

    assert set(payload) == {"sub", "sid", "auth_time", "via", "iat", "exp"}
    assert payload["exp"] - payload["iat"] == settings.PULSE_JWT_TTL_SECONDS


def test_a_token_expires_after_the_configured_lifetime(settings):
    settings.PULSE_JWT_TTL_SECONDS = 60
    long_ago = timezone.now() - timedelta(seconds=61)

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(tokens.issue(CLAIMS, now=long_ago))
    fresh = tokens.issue(CLAIMS, now=long_ago + timedelta(seconds=30))
    assert tokens.verify(fresh) == CLAIMS


def test_a_token_signed_with_another_secret_is_rejected(settings):
    token = tokens.issue(CLAIMS)
    settings.PULSE_JWT_SECRET = "a-different-secret-of-at-least-32-characters"

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token)


def test_a_token_whose_payload_was_edited_is_rejected():
    header, payload, signature = tokens.issue(CLAIMS).split(".")
    other = tokens.Claims(8, SESSION, 1_700_000_000, "password")
    other_payload = tokens.issue(other).split(".")[1]

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(f"{header}.{other_payload}.{signature}")


def test_an_unsigned_token_is_rejected():
    unsigned = jwt.encode({"sub": "7", "sid": str(SESSION)}, key="", algorithm="none")

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(unsigned)


def test_another_algorithm_is_rejected_even_with_the_right_secret(settings):
    now = timezone.now()
    token = jwt.encode(
        {"sub": "7", "sid": str(SESSION), "exp": now + timedelta(minutes=5)},
        settings.PULSE_JWT_SECRET,
        algorithm="HS512",
    )

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token)


def test_a_token_from_before_sessions_is_rejected(settings):
    """sub, iat and exp only, as /login issued them until sessions: log in again."""
    assert tokens.verify(forged(settings)) == CLAIMS
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(forged(settings, sid=None, auth_time=None, via=None))


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": None},
        {"iat": None},
        {"sub": None},
        {"sub": "not-a-number"},
        {"sid": None},
        {"sid": "not-a-uuid"},
        {"sid": 7},
        {"sub": "\uff17"},
        {"sub": " 7"},
        {"sub": 7},
        {"sid": "{" + str(SESSION) + "}"},
        {"sid": str(SESSION).upper()},
        {"sid": SESSION.hex},
        {"auth_time": None},
        {"auth_time": "1800000000"},
        {"auth_time": True},
        {"auth_time": 0},
        {"auth_time": 10**30},
        {"via": None},
        {"via": "magic"},
    ],
    ids=[
        "no expiry",
        "no issue time",
        "no subject",
        "subject is not an id",
        "no session",
        "session is not a uuid",
        "session is a number",
        "subject in fullwidth digits",
        "subject with a space",
        "subject is a number",
        "session in braces",
        "session in capitals",
        "session without dashes",
        "no auth_time",
        "auth_time is text",
        "auth_time is a boolean",
        "auth_time is zero",
        "auth_time after the token was issued",
        "no via",
        "via is neither password nor refresh",
    ],
)
def test_a_token_missing_or_with_a_wrong_claim_is_rejected(settings, overrides):
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(forged(settings, **overrides))


def test_a_token_from_reauth_carries_its_confirmation_time(settings):
    confirmed = tokens.Claims(7, SESSION, 1_700_000_000, "password", 1_700_000_600)

    token = tokens.issue(confirmed)

    assert tokens.verify(token) == confirmed
    payload = jwt.decode(
        token, settings.PULSE_JWT_SECRET, algorithms=[tokens.ALGORITHM]
    )
    assert payload["reauth_time"] == 1_700_000_600


def signed_at(now: int, settings, **claims) -> str:
    """A token issued at `now`, the second the test compares its reauth_time with."""
    payload = {
        "sub": "7",
        "sid": str(SESSION),
        "auth_time": now - 600,
        "via": "password",
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    return jwt.encode(payload, settings.PULSE_JWT_SECRET, algorithm=tokens.ALGORITHM)


def test_a_reauth_time_between_the_login_and_the_token_is_accepted(settings):
    now = int(timezone.now().timestamp())

    assert tokens.verify(signed_at(now, settings, reauth_time=now)).reauth_time == now
    assert tokens.verify(signed_at(now, settings, reauth_time=now - 600)).reauth_time


@pytest.mark.parametrize(
    "reauth_time",
    [
        None,  # present, but null
        "1700000000",
        True,
        "not a whole second",
        "before the login",
        "after the token",
    ],
)
def test_a_wrong_reauth_time_is_rejected(settings, reauth_time):
    now = int(timezone.now().timestamp())
    value = {
        "not a whole second": now - 300.5,
        "before the login": now - 601,
        "after the token": now + 1,
    }.get(reauth_time, reauth_time)

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(signed_at(now, settings, reauth_time=value))


def test_a_token_from_a_refresh_cannot_carry_a_reauth_time(settings):
    """A refresh never issues one, so with it the token is not Pulse's."""
    now = int(timezone.now().timestamp())

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(signed_at(now, settings, via="refresh", reauth_time=now))


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "Bearer x"])
def test_garbage_is_rejected(garbage):
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(garbage)


def test_a_refresh_token_is_32_random_bytes_url_safe():
    made = {tokens.new_refresh_token() for _ in range(100)}

    assert len(made) == 100
    assert {len(token) for token in made} == {43}
    assert all(set(token) <= set(URL_SAFE) for token in made)


def test_a_refresh_token_is_kept_as_its_sha256_in_hex():
    token = tokens.new_refresh_token()

    assert (
        tokens.refresh_token_hash(token) == hashlib.sha256(token.encode()).hexdigest()
    )
    assert len(tokens.refresh_token_hash(token)) == 64
