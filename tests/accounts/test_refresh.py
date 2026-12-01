"""POST /token/refresh: a refresh token works once, for new tokens of the same session.
Used a second time it ends the session. The session's end never moves."""

import logging
from datetime import timedelta
from typing import Any

import jwt
import pytest
from django.utils import timezone

from accounts import services, tokens
from accounts.errors import InvalidRefreshToken
from accounts.models import AccountEvent, RefreshToken, Session, User
from tests.conftest import TenantClient, membership_of

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Invalid or expired refresh token."}


@pytest.fixture
def walid() -> User:
    user = User.objects.create_user("walid@example.com")
    membership_of(user)
    return user


@pytest.fixture
def login(walid) -> services.Issued:
    return services.start_session(walid)


def refresh(anon, refresh_token: str):
    return anon.post("/token/refresh", {"refresh_token": refresh_token})


def claims_of(access_token: str, settings) -> dict[str, Any]:
    claims: dict[str, Any] = jwt.decode(
        access_token, settings.PULSE_JWT_SECRET, algorithms=[tokens.ALGORITHM]
    )
    return claims


def works(access_token: str) -> bool:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client.get("/monitors/").status_code == 200


def events(user: User) -> list[str]:
    written = AccountEvent.objects.filter(user=user).order_by("id")
    return list(written.values_list("action", flat=True))


# A refresh


def test_a_refresh_answers_new_tokens_and_the_old_refresh_token_stops(
    anon, login, walid, settings
):
    response = refresh(anon, login.refresh_token)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "access_token",
        "token_type",
        "expires_in",
        "refresh_token",
        "refresh_expires_in",
    }
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == settings.PULSE_JWT_TTL_SECONDS
    assert body["refresh_token"] != login.refresh_token
    assert response.headers["Cache-Control"] == "no-store"
    assert works(body["access_token"])
    assert refresh(anon, login.refresh_token).status_code == 401


def test_a_refresh_keeps_the_session_and_its_end(anon, login, walid, settings):
    session = Session.objects.get(user=walid)

    body = refresh(anon, login.refresh_token).json()

    assert claims_of(body["access_token"], settings)["sid"] == str(session.pk)
    after = Session.objects.get(user=walid)
    assert after.expires_at == session.expires_at
    assert after.created_at == session.created_at
    assert after.last_used_at > session.last_used_at


def test_the_new_refresh_token_is_stored_hashed_and_created_as_the_old_is_used(
    anon, login, walid
):
    body = refresh(anon, login.refresh_token).json()

    old = RefreshToken.objects.get(
        token_hash=tokens.refresh_token_hash(login.refresh_token)
    )
    new = RefreshToken.objects.get(
        token_hash=tokens.refresh_token_hash(body["refresh_token"])
    )
    assert old.used_at is not None
    assert new.created_at == old.used_at
    assert new.used_at is None and new.session_id == old.session_id
    assert new.expires_at == old.session.expires_at


def test_refresh_expires_in_counts_down_to_the_new_tokens_end(walid):
    login_at = timezone.now() - timedelta(days=10)
    first = services.start_session(walid, now=login_at)

    later = services.refresh(first.refresh_token, now=login_at + timedelta(days=4))

    assert first.refresh_expires_in == 30 * 86400
    assert later.refresh_expires_in == 26 * 86400
    new = RefreshToken.objects.get(
        token_hash=tokens.refresh_token_hash(later.refresh_token)
    )
    assert new.expires_at == login_at + timedelta(days=30)


def test_a_refresh_tokens_end_is_its_own_or_its_sessions_whichever_is_first(
    walid, monkeypatch
):
    """With a refresh token shorter-lived than the session, both ends are stored."""
    monkeypatch.setattr(services, "REFRESH_TOKEN_LIFETIME", timedelta(days=1))
    now = timezone.now()

    issued = services.start_session(walid, now=now)

    row = RefreshToken.objects.get(
        token_hash=tokens.refresh_token_hash(issued.refresh_token)
    )
    assert row.expires_at == now + timedelta(days=1)
    assert row.session.expires_at == now + timedelta(days=30)
    assert issued.refresh_expires_in == 86400


def test_after_a_refresh_auth_time_is_still_the_login_and_via_says_refresh(
    walid, settings
):
    login_at = timezone.now().replace(microsecond=0) - timedelta(minutes=2)
    first = services.start_session(walid, now=login_at)

    later = services.refresh(first.refresh_token, now=login_at + timedelta(minutes=1))

    claims = claims_of(later.access_token, settings)
    assert claims["auth_time"] == int(login_at.timestamp())
    assert claims["iat"] == int((login_at + timedelta(minutes=1)).timestamp())
    assert claims["via"] == "refresh"
    assert "reauth_time" not in claims
    assert claims_of(first.access_token, settings)["via"] == "password"


def test_no_access_token_is_needed_and_a_bad_one_is_ignored(anon, login):
    anon.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")

    assert refresh(anon, login.refresh_token).status_code == 200


def test_a_refresh_writes_no_event(anon, login, walid):
    refresh(anon, login.refresh_token)

    assert events(walid) == ["login"]


# Reuse: the session ends


def test_a_refresh_token_used_twice_ends_the_session(anon, login, walid):
    new = refresh(anon, login.refresh_token).json()

    again = refresh(anon, login.refresh_token)

    assert again.status_code == 401
    assert again.json() == REFUSED
    assert Session.objects.get(user=walid).revoked_at is not None
    assert events(walid) == ["login", "refresh_reused"]
    assert not works(new["access_token"])
    assert not works(login.access_token)
    assert refresh(anon, new["refresh_token"]).status_code == 401


def test_reuse_after_several_rotations_ends_the_session(anon, login, walid):
    tokens_seen = [login.refresh_token]
    for _ in range(3):
        tokens_seen.append(refresh(anon, tokens_seen[-1]).json()["refresh_token"])

    assert refresh(anon, tokens_seen[1]).status_code == 401

    assert Session.objects.get(user=walid).revoked_at is not None
    assert refresh(anon, tokens_seen[-1]).status_code == 401
    # Each later attempt is of an ended session: nothing more is recorded.
    assert refresh(anon, tokens_seen[0]).status_code == 401
    assert events(walid) == ["login", "refresh_reused"]


def test_the_thief_refreshing_first_makes_walids_refresh_the_reuse(anon, login, walid):
    stolen = login.refresh_token
    thiefs = refresh(anon, stolen).json()

    walids = refresh(anon, login.refresh_token)

    assert walids.status_code == 401
    assert not works(thiefs["access_token"])
    assert refresh(anon, thiefs["refresh_token"]).status_code == 401


def test_an_owner_back_after_29_days_ends_the_session_a_thief_took_over():
    alice = User.objects.create_user("alice@example.com")
    at = timezone.now() - timedelta(days=29, hours=1)
    owners = services.start_session(alice, now=at)
    thiefs = services.refresh(owners.refresh_token, now=at + timedelta(hours=1))
    for day in range(1, 29):
        thiefs = services.refresh(thiefs.refresh_token, now=at + timedelta(days=day))

    with pytest.raises(InvalidRefreshToken):
        services.refresh(owners.refresh_token)

    with pytest.raises(InvalidRefreshToken):
        services.refresh(thiefs.refresh_token)
    assert events(alice) == ["login", "refresh_reused"]


def test_a_reuse_keeps_its_revocation_although_it_raises(login, walid):
    """Inside the test's transaction; the commit itself is test_refresh_race.py's."""
    services.refresh(login.refresh_token)

    with pytest.raises(InvalidRefreshToken):
        services.refresh(login.refresh_token)

    assert Session.objects.get(user=walid).revoked_at is not None


def test_a_reuse_event_has_the_address_and_request_id(anon, login, walid):
    refresh(anon, login.refresh_token)

    anon.post(
        "/token/refresh",
        {"refresh_token": login.refresh_token},
        REMOTE_ADDR="198.51.100.9",
        HTTP_X_REQUEST_ID="reuse-1",
    )

    event = AccountEvent.objects.get(user=walid, action="refresh_reused")
    assert (event.address, event.request_id) == ("198.51.100.9", "reuse-1")


def test_a_reuse_is_logged_at_warning_with_the_user_and_session(
    anon, login, walid, caplog
):
    refresh(anon, login.refresh_token)
    caplog.set_level(logging.INFO, logger="accounts.services")

    refresh(anon, login.refresh_token)

    (record,) = [r for r in caplog.records if r.name == "accounts.services"]
    assert record.levelno == logging.WARNING
    assert record.user_id == walid.pk
    assert record.session_id == str(Session.objects.get(user=walid).pk)


def test_another_persons_session_is_untouched_by_a_reuse(anon, login, walid):
    bob = User.objects.create_user("bob@example.com")
    membership_of(bob)
    bobs = services.start_session(bob)
    refresh(anon, login.refresh_token)

    refresh(anon, login.refresh_token)

    assert Session.objects.get(user=bob).revoked_at is None
    assert works(bobs.access_token)
    assert events(bob) == ["login"]


# Refused, nothing recorded


def test_an_unknown_token_is_401_with_the_same_body_as_a_reuse(anon, login, walid):
    unknown = refresh(anon, tokens.new_refresh_token())
    refresh(anon, login.refresh_token)
    reused = refresh(anon, login.refresh_token)

    assert unknown.status_code == reused.status_code == 401
    assert unknown.content == reused.content
    assert unknown.json() == REFUSED


def test_an_unknown_token_ends_nothing(anon, login, walid):
    assert refresh(anon, tokens.new_refresh_token()).status_code == 401

    assert Session.objects.get(user=walid).revoked_at is None
    assert events(walid) == ["login"]
    assert works(login.access_token)


def test_a_refresh_token_past_its_own_end_in_an_open_session_is_401(anon, login, walid):
    RefreshToken.objects.filter(session__user=walid).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    response = refresh(anon, login.refresh_token)

    assert response.status_code == 401
    assert response.json() == REFUSED
    session = Session.objects.get(user=walid)
    assert session.revoked_at is None and session.expires_at > timezone.now()
    assert works(login.access_token)
    assert events(walid) == ["login"]


def test_past_the_sessions_end_its_refresh_and_access_tokens_are_401(
    anon, login, walid
):
    Session.objects.filter(user=walid).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    assert refresh(anon, login.refresh_token).status_code == 401
    assert not works(login.access_token)
    assert events(walid) == ["login"]


def test_a_used_token_of_an_ended_session_records_nothing(anon, login, walid):
    refresh(anon, login.refresh_token)
    Session.objects.filter(user=walid).update(revoked_at=timezone.now())

    assert refresh(anon, login.refresh_token).status_code == 401
    assert events(walid) == ["login"]


def test_a_revoked_sessions_refresh_token_is_401(anon, login, walid):
    Session.objects.filter(user=walid).update(revoked_at=timezone.now())

    assert refresh(anon, login.refresh_token).json() == REFUSED
    assert events(walid) == ["login"]


@pytest.mark.parametrize(
    "body",
    [{}, {"refresh_token": ""}, {"refresh_token": "x" * 129}],
    ids=["missing", "blank", "too long"],
)
def test_a_body_without_a_refresh_token_is_400(anon, body):
    response = anon.post("/token/refresh", body, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"refresh_token"}


def test_refresh_counts_against_the_general_limit_not_logins(
    anon, login, settings, one_clock_minute
):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 2
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 1
    first = refresh(anon, login.refresh_token)
    second = refresh(anon, first.json()["refresh_token"])

    third = refresh(anon, second.json()["refresh_token"])

    assert (first.status_code, second.status_code) == (200, 200)
    assert third.status_code == 429
    assert "Retry-After" in third.headers
