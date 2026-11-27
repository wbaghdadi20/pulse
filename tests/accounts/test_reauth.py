"""POST /reauth: the password again, for an access token of the same session that
counts as a recent password."""

from datetime import timedelta
from typing import Any

import jwt
import pytest
from django.utils import timezone

from accounts import services, tokens
from accounts.errors import SessionEnded
from accounts.models import AccountEvent, Session, User
from tests.conftest import TenantClient

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only Bob knows"


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com", PASSWORD)


def client_with(access_token: str) -> TenantClient:
    client = TenantClient(REMOTE_ADDR="203.0.113.7")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client


def claims_of(access_token: str, settings) -> dict[str, Any]:
    return jwt.decode(
        access_token,
        settings.PULSE_JWT_SECRET,
        algorithms=["HS256"],
        options={"verify_exp": False},
    )


def verified(issued: services.Issued) -> tokens.Claims:
    return tokens.verify(issued.access_token)


def reauth(access_token: str, password: str = PASSWORD):
    return client_with(access_token).post(
        "/reauth", {"password": password}, format="json"
    )


def test_reauth_answers_an_access_token_of_the_same_session(bob, settings):
    login_at = timezone.now().replace(microsecond=0) - timedelta(minutes=20)
    first = services.start_session(bob, now=login_at)
    later = services.refresh(first.refresh_token, now=login_at + timedelta(minutes=14))

    response = reauth(later.access_token)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == settings.PULSE_JWT_TTL_SECONDS
    assert response.headers["Cache-Control"] == "no-store"
    claims = claims_of(body["access_token"], settings)
    assert claims["sid"] == claims_of(first.access_token, settings)["sid"]
    assert claims["auth_time"] == int(login_at.timestamp())
    assert claims["via"] == "password"
    assert abs(claims["reauth_time"] - timezone.now().timestamp()) < 5
    assert claims["reauth_time"] == claims["iat"]


def test_the_new_token_works_and_the_refresh_token_is_unchanged(bob):
    issued = services.start_session(bob)

    new = reauth(issued.access_token).json()["access_token"]

    assert client_with(new).get("/me/sessions").status_code == 200
    # The old access token keeps working until it expires.
    assert client_with(issued.access_token).get("/me/sessions").status_code == 200
    refreshed = TenantClient().post(
        "/token/refresh", {"refresh_token": issued.refresh_token}, format="json"
    )
    assert refreshed.status_code == 200
    assert Session.objects.filter(user=bob).count() == 1


def test_reauth_writes_one_reauth_event_and_moves_last_used_at(bob):
    login_at = timezone.now() - timedelta(minutes=10)
    issued = services.start_session(bob, now=login_at)

    response = client_with(issued.access_token).post(
        "/reauth", {"password": PASSWORD}, HTTP_X_REQUEST_ID="reauth-1", format="json"
    )

    assert response.status_code == 200
    events = AccountEvent.objects.filter(user=bob).order_by("at", "pk")
    assert [e.action for e in events] == ["login", "reauth"]
    latest = events.last()
    assert latest is not None
    assert latest.address == "203.0.113.7"
    assert latest.request_id == "reauth-1"
    session = Session.objects.get(user=bob)
    assert timezone.now() - session.last_used_at < timedelta(seconds=5)
    assert session.created_at == login_at  # the login did not move


def test_a_wrong_password_is_403_invalid_password_and_a_reauth_failed_event(bob):
    login_at = timezone.now() - timedelta(minutes=10)
    issued = services.start_session(bob, now=login_at)

    response = client_with(issued.access_token).post(
        "/reauth", {"password": "not Bob's"}, HTTP_X_REQUEST_ID="guess-1", format="json"
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Wrong password.", "code": "invalid_password"}
    events = AccountEvent.objects.filter(user=bob).order_by("at", "pk")
    assert [e.action for e in events] == ["login", "reauth_failed"]
    failed = events.last()
    assert failed is not None
    assert (failed.address, failed.request_id) == ("203.0.113.7", "guess-1")
    assert Session.objects.get(user=bob).last_used_at == login_at


def test_an_account_without_a_usable_password_cannot_confirm(db):
    nobody = User.objects.create_user("no-password@example.com")
    issued = services.start_session(nobody)

    response = reauth(issued.access_token, password="")

    assert response.status_code == 400  # blank
    response = reauth(issued.access_token, password="anything")
    assert response.json()["code"] == "invalid_password"


def test_without_a_token_reauth_is_401(bob):
    response = TenantClient().post("/reauth", {"password": PASSWORD}, format="json")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_a_token_of_an_ended_session_cannot_reauth(bob):
    issued = services.start_session(bob)
    Session.objects.filter(user=bob).update(revoked_at=timezone.now())

    assert reauth(issued.access_token).status_code == 401


def test_a_session_ended_while_reauth_runs_gets_no_token(bob):
    """The token was checked, then the session ended before the confirmation wrote."""
    issued = services.start_session(bob)
    claims = verified(issued)
    Session.objects.filter(user=bob).update(revoked_at=timezone.now())

    with pytest.raises(SessionEnded):
        services.reauth(bob, claims, PASSWORD)
    assert not AccountEvent.objects.filter(user=bob, action="reauth").exists()


def test_over_http_a_session_ended_while_reauth_runs_answers_401(bob, monkeypatch):
    issued = services.start_session(bob)
    check_password = User.check_password

    def ended_meanwhile(user: User, raw: str) -> bool:
        Session.objects.filter(user=bob).update(revoked_at=timezone.now())
        return check_password(user, raw)

    monkeypatch.setattr(User, "check_password", ended_meanwhile)

    response = reauth(issued.access_token)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired token."}
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_reauth_is_outside_organizations(bob):
    issued = services.start_session(bob)

    response = client_with(issued.access_token).post(
        "/t/acme/reauth", {"password": PASSWORD}, format="json"
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "body", [{}, {"password": ""}, {"password": "x" * 129}, {"password": None}]
)
def test_a_missing_or_impossible_password_is_400(bob, body):
    issued = services.start_session(bob)

    response = client_with(issued.access_token).post("/reauth", body, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"password"}


def test_reauth_counts_against_the_login_limit_per_address(
    bob, settings, one_clock_minute
):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2
    issued = services.start_session(bob)
    login = TenantClient(REMOTE_ADDR="203.0.113.7").post(
        "/login", {"email": "bob@example.com", "password": PASSWORD}, format="json"
    )
    assert login.status_code == 200

    codes = [reauth(issued.access_token).status_code for _ in range(2)]

    assert codes == [200, 429]


def test_no_log_line_holds_the_password_or_a_token(bob, caplog):
    issued = services.start_session(bob)
    caplog.set_level("DEBUG")

    new = reauth(issued.access_token).json()["access_token"]
    reauth(issued.access_token, password="a wrong guess of Bob's")

    lines = [f"{r.getMessage()} {vars(r)}" for r in caplog.records]
    for secret in (PASSWORD, "a wrong guess of Bob's", issued.access_token, new):
        assert not [line for line in lines if secret in line]


def test_a_reauth_for_another_persons_session_changes_nothing(bob):
    """The service is only called with the caller's own claims, but checks anyway."""
    walid = User.objects.create_user("walid@example.com", "walid's own passphrase")
    theirs = services.start_session(walid)
    claims = verified(theirs)

    with pytest.raises(SessionEnded):
        services.reauth(bob, claims, PASSWORD)
    assert not AccountEvent.objects.filter(action="reauth").exists()
