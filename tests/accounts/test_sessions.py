"""Sessions: a login opens one of 30 days, and every request checks that the access
token's session is still open, in the query that already loads the user."""

import logging
import os
import subprocess
import sys
import uuid
from datetime import timedelta
from typing import Any

import jwt
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import services, tokens
from accounts.models import AccountEvent, RefreshToken, Session, User
from tests.conftest import TenantClient, membership_of, session_id_of

pytestmark = pytest.mark.django_db

EMAIL = "alice@example.com"
PASSWORD = "correct horse battery"
THIRTY_DAYS = 30 * 24 * 3600


@pytest.fixture
def account() -> User:
    """A member of acme, where the token is tried."""
    user = User.objects.create_user(EMAIL, PASSWORD)
    membership_of(user)
    return user


def log_in(client, **headers) -> dict[str, Any]:
    response = client.post("/login", {"email": EMAIL, "password": PASSWORD}, **headers)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def claims_of(access_token: str, settings) -> dict[str, Any]:
    claims: dict[str, Any] = jwt.decode(
        access_token, settings.PULSE_JWT_SECRET, algorithms=[tokens.ALGORITHM]
    )
    return claims


def with_token(access_token: str) -> TenantClient:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client


# Login


def test_login_answers_an_access_token_of_15_minutes_and_a_refresh_token(
    anon, account, settings
):
    response = anon.post("/login", {"email": EMAIL, "password": PASSWORD})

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
    assert body["refresh_expires_in"] == THIRTY_DAYS
    assert response.headers["Cache-Control"] == "no-store"


def test_an_access_token_lasts_15_minutes_unless_the_server_says_otherwise():
    unset = {k: v for k, v in os.environ.items() if k != "PULSE_JWT_TTL_SECONDS"}
    read = "import django; django.setup(); from django.conf import settings as s; "
    shown = subprocess.run(
        [sys.executable, "-c", read + "print(s.PULSE_JWT_TTL_SECONDS)"],
        env={**unset, "DJANGO_SETTINGS_MODULE": "config.settings"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert shown.stdout.strip() == "900"


def test_login_opens_a_session_of_30_days_from_the_login(anon, account):
    before = timezone.now()
    log_in(anon, HTTP_USER_AGENT="pulse-cli/1.0 " + "x" * 200)
    after = timezone.now()

    session = Session.objects.get(user=account)
    assert before <= session.created_at <= after
    assert session.last_used_at == session.created_at
    assert session.expires_at == session.created_at + timedelta(days=30)
    assert session.revoked_at is None
    assert session.label == ("pulse-cli/1.0 " + "x" * 200)[:100]


def test_a_user_agent_with_a_nul_is_stored_without_it(account):
    services.start_session(account, label="pulse-cli\x00/1.0")

    assert Session.objects.get(user=account).label == "pulse-cli/1.0"


def test_the_refresh_token_is_stored_as_its_hash_only(anon, account):
    body = log_in(anon)

    (row,) = RefreshToken.objects.filter(session__user=account)
    assert row.token_hash == tokens.refresh_token_hash(body["refresh_token"])
    assert row.used_at is None
    assert row.expires_at == row.session.expires_at
    with connection.cursor() as cursor:
        cursor.execute("SELECT row_to_json(t)::text FROM refresh_tokens t")
        stored = " ".join(text for (text,) in cursor.fetchall())
    assert body["refresh_token"] not in stored


def test_refresh_tokens_written_together_keep_their_whole_hash(account):
    issued = services.start_session(account)
    session = Session.objects.get(pk=session_id_of(issued.access_token))
    hashes = [tokens.refresh_token_hash(tokens.new_refresh_token()) for _ in range(2)]

    RefreshToken.objects.bulk_create(
        RefreshToken(
            session=session,
            token_hash=digest,
            created_at=session.created_at,
            expires_at=session.expires_at,
        )
        for digest in hashes
    )

    stored = RefreshToken.objects.filter(token_hash__in=hashes)
    assert sorted(stored.values_list("token_hash", flat=True)) == sorted(hashes)


def test_login_writes_a_login_event_with_the_address_and_request_id(anon, account):
    response = anon.post(
        "/login",
        {"email": EMAIL, "password": PASSWORD},
        REMOTE_ADDR="203.0.113.7",
        HTTP_X_REQUEST_ID="login-request-1",
    )

    assert response.status_code == 200
    (event,) = AccountEvent.objects.filter(user=account)
    assert event.action == "login"
    assert event.address == "203.0.113.7"
    assert event.request_id == "login-request-1"
    assert event.at == Session.objects.get(user=account).created_at


def test_a_failed_login_opens_no_session_and_writes_only_login_failed(anon, account):
    response = anon.post("/login", {"email": EMAIL, "password": "nope-nope-nope"})

    assert response.status_code == 401
    assert not Session.objects.exists()
    assert list(AccountEvent.objects.values_list("action", flat=True)) == [
        "login_failed"
    ]


def test_each_login_is_a_session_of_its_own(anon, account, settings):
    first, second = log_in(anon), log_in(anon)

    sessions = {claims_of(b["access_token"], settings)["sid"] for b in (first, second)}
    assert len(sessions) == 2
    assert Session.objects.filter(user=account).count() == 2


def test_a_logins_access_token_names_its_session_and_the_password_login(
    anon, account, settings
):
    body = log_in(anon)

    claims = claims_of(body["access_token"], settings)
    session = Session.objects.get(user=account)
    assert set(claims) == {"sub", "sid", "auth_time", "via", "iat", "exp"}
    assert claims["sub"] == str(account.pk)
    assert claims["sid"] == str(session.pk)
    assert claims["auth_time"] == int(session.created_at.timestamp())
    assert claims["via"] == "password"


def test_an_address_that_is_not_one_is_stored_as_none(account):
    services.start_session(account, address="not an address")

    assert AccountEvent.objects.get(user=account).address is None


def test_an_ipv6_address_with_a_zone_is_stored_without_it(account):
    services.start_session(account, address="fe80::1%eth0")

    assert AccountEvent.objects.get(user=account).address == "fe80::1"


def test_a_login_that_fails_after_its_session_is_written_leaves_nothing(
    account, monkeypatch
):
    def fail(*args: object) -> None:
        raise RuntimeError("the event could not be written")

    monkeypatch.setattr(services, "record_event", fail)

    with pytest.raises(RuntimeError):
        services.start_session(account)
    assert not Session.objects.exists()
    assert not RefreshToken.objects.exists()


# Every request


def test_the_token_of_a_revoked_session_answers_401_from_its_next_request(
    anon, account
):
    client = with_token(log_in(anon)["access_token"])
    assert client.get("/monitors/").status_code == 200
    assert client.get("/me/organizations").status_code == 200

    Session.objects.filter(user=account).update(revoked_at=timezone.now())

    inside, outside = client.get("/monitors/"), client.get("/me/organizations")
    assert inside.status_code == outside.status_code == 401
    assert inside.json() == outside.json() == {"detail": "Invalid or expired token."}


def test_another_open_session_of_the_same_person_does_not_keep_a_revoked_one_in(
    anon, account
):
    """The session's id and its state are checked on one row of sessions."""
    laptop = with_token(log_in(anon)["access_token"])
    phone = with_token(log_in(anon)["access_token"])
    laptops = Session.objects.filter(user=account).order_by("created_at").first()
    assert laptops is not None
    Session.objects.filter(pk=laptops.pk).update(revoked_at=timezone.now())

    assert laptop.get("/monitors/").status_code == 401
    assert laptop.get("/me/organizations").status_code == 401
    assert phone.get("/monitors/").status_code == 200
    assert phone.get("/me/organizations").status_code == 200


def test_at_its_sessions_end_the_access_token_stops_working(anon, account):
    client = with_token(log_in(anon)["access_token"])
    Session.objects.filter(user=account).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    assert client.get("/monitors/").status_code == 401
    assert client.get("/me/organizations").status_code == 401


def test_a_token_of_a_session_that_does_not_exist_answers_401(account):
    forged = tokens.issue(
        tokens.Claims(account.pk, uuid.uuid4(), 1_700_000_000, "password")
    )

    assert with_token(forged).get("/monitors/").status_code == 401
    assert with_token(forged).get("/me/organizations").status_code == 401


def test_a_token_naming_another_persons_session_answers_401(anon, account):
    """sid and sub must agree: someone else's session id opens nothing."""
    log_in(anon)
    bob = User.objects.create_user("bob@example.com")
    membership_of(bob)
    alices = Session.objects.get(user=account).pk
    forged = tokens.issue(tokens.Claims(bob.pk, alices, 1_700_000_000, "password"))

    assert with_token(forged).get("/monitors/").status_code == 401
    assert with_token(forged).get("/me/organizations").status_code == 401


def test_a_token_without_sid_answers_401(account, settings):
    """As /login issued them before sessions: everyone logs in again once."""
    now = timezone.now()
    old = jwt.encode(
        {"sub": str(account.pk), "iat": now, "exp": now + timedelta(minutes=5)},
        settings.PULSE_JWT_SECRET,
        algorithm=tokens.ALGORITHM,
    )

    assert with_token(old).get("/monitors/").status_code == 401
    assert with_token(old).get("/me/organizations").status_code == 401


def test_a_revoked_session_of_a_non_member_is_401_not_404(anon, account, globex):
    """Inside /t/<slug>/ the token is checked before the membership."""
    client = with_token(log_in(anon)["access_token"])
    assert client.get("/t/globex/monitors/").status_code == 404

    Session.objects.filter(user=account).update(revoked_at=timezone.now())

    assert client.get("/t/globex/monitors/").status_code == 401


def test_deleting_a_user_in_sql_deletes_their_sessions_tokens_and_events():
    """In the database, not only in Django: make restore-tenant-undo deletes users
    with SQL, after their memberships."""
    alice = User.objects.create_user(EMAIL, PASSWORD)
    services.start_session(alice)

    with connection.cursor() as cursor:
        # Or the trigger on account_events refuses the cascade (docs/adr/0044).
        cursor.execute("SELECT set_config('pulse.audit_retention', 'on', true)")
        cursor.execute("DELETE FROM users WHERE id = %s", [alice.pk])

    assert not Session.objects.exists()
    assert not RefreshToken.objects.exists()
    assert not AccountEvent.objects.exists()


def test_an_ordinary_request_writes_nothing(anon, account):
    client = with_token(log_in(anon)["access_token"])
    before = Session.objects.get(user=account).last_used_at

    with CaptureQueriesContext(connection) as queries:
        assert client.get("/monitors/").status_code == 200

    assert Session.objects.get(user=account).last_used_at == before
    assert not [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
    ]


@pytest.mark.parametrize("path", ["/monitors/", "/me/organizations"])
def test_the_session_is_checked_in_the_query_that_loads_the_user(anon, account, path):
    """The user's query joins the session. The statement counts themselves are
    unchanged: test_keyset_pagination.py and test_my_organizations.py hold them."""
    client = with_token(log_in(anon)["access_token"])

    with CaptureQueriesContext(connection) as queries:
        assert client.get(path).status_code == 200

    statements = [q["sql"] for q in queries]
    loading_the_user = [sql for sql in statements if '"users"' in sql]
    assert len(loading_the_user) == 1
    assert '"sessions"' in loading_the_user[0]
    assert [sql for sql in statements if '"sessions"' in sql] == loading_the_user


def test_no_log_line_holds_a_token(anon, account, caplog):
    caplog.set_level(logging.DEBUG)
    body = log_in(anon)
    client = with_token(body["access_token"])
    client.get("/monitors/")
    refreshed = anon.post("/token/refresh", {"refresh_token": body["refresh_token"]})
    anon.post("/token/refresh", {"refresh_token": body["refresh_token"]})  # reuse
    client.get("/monitors/")

    assert refreshed.status_code == 200
    secrets = [
        body["access_token"],
        body["refresh_token"],
        refreshed.json()["access_token"],
        refreshed.json()["refresh_token"],
    ]
    assert "refresh token reused" in caplog.text
    for record in caplog.records:
        line = f"{record.getMessage()} {record.__dict__}"
        assert not [s for s in secrets if s in line], record.getMessage()


def test_what_a_login_hands_out_shows_no_token_when_printed(account):
    issued = services.start_session(account)

    assert issued.access_token not in repr(issued)
    assert issued.refresh_token not in repr(issued)
