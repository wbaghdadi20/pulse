"""POST /logout ends the access token's session; POST /logout/all ends every session
of the caller. Both answer 204 and write one `logout` event."""

import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts import services
from accounts.models import AccountEvent, Session, User
from tests.conftest import TenantClient, membership_of

pytestmark = pytest.mark.django_db


@pytest.fixture
def walid() -> User:
    user = User.objects.create_user("walid@example.com")
    membership_of(user)
    return user


@pytest.fixture
def bob() -> User:
    user = User.objects.create_user("bob@example.com")
    membership_of(user)
    return user


def with_token(issued: services.Issued, **extra) -> TenantClient:
    client = TenantClient(**extra)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued.access_token}")
    return client


def works(issued: services.Issued) -> bool:
    """The access token opens an organization's endpoint and one outside /t/."""
    client = with_token(issued)
    statuses = {client.get("/monitors/").status_code}
    statuses.add(client.get("/me/organizations").status_code)
    assert len(statuses) == 1, statuses
    return statuses == {200}


def refreshes(issued: services.Issued) -> bool:
    body = {"refresh_token": issued.refresh_token}
    return TenantClient().post("/token/refresh", body).status_code == 200


def actions_of(user: User) -> list[str]:
    return list(
        AccountEvent.objects.filter(user=user)
        .order_by("at", "pk")
        .values_list("action", flat=True)
    )


# POST /logout


def test_after_logout_the_access_token_and_its_refresh_token_answer_401(walid):
    laptop = services.start_session(walid)

    response = with_token(laptop).post("/logout")

    assert response.status_code == 204
    assert response.content == b""
    assert not works(laptop)
    assert not refreshes(laptop)


def test_logout_ends_only_its_own_session(walid):
    laptop, phone = services.start_session(walid), services.start_session(walid)

    with_token(laptop).post("/logout")

    assert works(phone)
    assert refreshes(phone)


def test_logout_writes_one_logout_event_with_the_address_and_request_id(walid):
    laptop = services.start_session(walid)

    response = with_token(laptop, REMOTE_ADDR="203.0.113.7").post("/logout")

    assert actions_of(walid) == ["login", "logout"]
    event = AccountEvent.objects.get(action="logout")
    assert event.address == "203.0.113.7"
    assert event.request_id == response.headers["X-Request-ID"]


def test_logging_out_twice_with_one_access_token_answers_401_the_second_time(walid):
    laptop = services.start_session(walid)
    client = with_token(laptop)
    assert client.post("/logout").status_code == 204

    second = client.post("/logout")

    assert second.status_code == 401
    assert second.json() == {"detail": "Invalid or expired token."}
    assert actions_of(walid) == ["login", "logout"]


def test_a_refresh_of_a_logged_out_session_is_not_a_reuse(walid):
    laptop = services.start_session(walid)
    with_token(laptop).post("/logout")

    assert not refreshes(laptop)

    assert actions_of(walid) == ["login", "logout"]


def test_logout_works_with_a_token_from_a_refresh(walid):
    login = services.start_session(walid)
    refreshed = services.refresh(login.refresh_token)

    assert with_token(refreshed).post("/logout").status_code == 204

    assert not works(refreshed)


def test_logout_takes_no_body_and_ignores_one(walid):
    laptop = services.start_session(walid)

    response = with_token(laptop).post(
        "/logout", {"session": "someone else's"}, format="json"
    )

    assert response.status_code == 204
    assert Session.objects.get().revoked_at is not None


def test_logout_inside_an_organization_is_not_a_route(walid):
    """Logging out is about the person, not an organization: outside /t/ only."""
    laptop = services.start_session(walid)

    assert with_token(laptop).post("/t/acme/logout").status_code == 404

    assert works(laptop)


def test_a_logout_that_lost_a_race_raises_nothing_and_writes_nothing(walid):
    """The second of two logouts with one token: its session is already ended."""
    services.start_session(walid)
    session = Session.objects.get()
    services.log_out(walid.pk, session.pk)

    services.log_out(walid.pk, session.pk)

    assert actions_of(walid) == ["login", "logout"]


# POST /logout/all


def test_logout_all_from_one_device_ends_the_others_access_and_refresh(walid):
    laptop, phone = services.start_session(walid), services.start_session(walid)

    response = with_token(phone).post("/logout/all")

    assert response.status_code == 204
    assert response.content == b""
    for device in (laptop, phone):
        assert not works(device)
        assert not refreshes(device)
    assert not Session.objects.filter(revoked_at__isnull=True).exists()


def test_logout_all_writes_one_logout_event(walid):
    phone = services.start_session(walid)
    services.start_session(walid)
    services.start_session(walid)

    with_token(phone, REMOTE_ADDR="203.0.113.7").post("/logout/all")

    assert actions_of(walid) == ["login", "login", "login", "logout"]
    assert AccountEvent.objects.get(action="logout").address == "203.0.113.7"


def test_logout_all_ends_nobody_elses_session(walid, bob):
    phone = services.start_session(walid)
    bobs = services.start_session(bob)

    with_token(phone).post("/logout/all")

    assert works(bobs)
    assert refreshes(bobs)
    assert actions_of(bob) == ["login"]


def test_logout_all_leaves_an_ended_session_as_it_was(walid):
    phone = services.start_session(walid)
    old = services.start_session(walid)
    with_token(old).post("/logout")
    revoked_at = Session.objects.get(revoked_at__isnull=False).revoked_at

    with_token(phone).post("/logout/all")

    assert Session.objects.filter(revoked_at=revoked_at).count() == 1


# Without a token


@pytest.mark.parametrize("path", ["/logout", "/logout/all"])
def test_logging_out_needs_an_access_token(anon, walid, path):
    services.start_session(walid)

    response = anon.post(path)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert Session.objects.get().revoked_at is None


def test_no_log_line_of_a_logout_an_eviction_or_the_cleanup_holds_a_token(
    walid, caplog
):
    caplog.set_level(logging.DEBUG)
    an_hour_ago = timezone.now() - timedelta(hours=1)
    logins = [services.start_session(walid, now=an_hour_ago)]
    logins += [services.start_session(walid) for _ in range(10)]
    with_token(logins[10]).post("/logout")
    with_token(logins[9]).post("/logout/all")
    deleted = services.delete_ended_sessions(now=timezone.now() + timedelta(days=31))

    assert deleted == 11
    assert "session ended by the limit" in caplog.text
    assert "deleted 11 ended sessions" in caplog.text
    secrets = [t for i in logins for t in (i.access_token, i.refresh_token)]
    for record in caplog.records:
        line = f"{record.getMessage()} {record.__dict__}"
        assert not [s for s in secrets if s in line], record.getMessage()
