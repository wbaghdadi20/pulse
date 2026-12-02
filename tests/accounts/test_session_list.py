"""GET /me/sessions lists the caller's open sessions; DELETE /me/sessions/<id> ends
one of them. Someone else's session is never shown, and answers 404."""

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import services
from accounts.models import AccountEvent, Session, User
from tests.conftest import TenantClient, session_id_of

pytestmark = pytest.mark.django_db

FIELDS = {"id", "label", "created_at", "last_used_at", "expires_at", "current"}


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice@example.com")


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com")


def with_token(issued: services.Issued, **extra) -> TenantClient:
    client = TenantClient(**extra)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued.access_token}")
    return client


def session_of(issued: services.Issued) -> Session:
    return Session.objects.get(pk=session_id_of(issued.access_token))


def used(issued: services.Issued, minutes_ago: int) -> None:
    moment = timezone.now() - timedelta(minutes=minutes_ago)
    Session.objects.filter(pk=session_of(issued).pk).update(last_used_at=moment)


# GET /me/sessions


def test_the_list_shows_the_callers_open_sessions_most_recently_used_first(alice):
    laptop = services.start_session(alice, "Firefox on the laptop")
    phone = services.start_session(alice, "Pulse for Android")
    tablet = services.start_session(alice, "Safari on the tablet")
    used(laptop, minutes_ago=1)
    used(phone, minutes_ago=30)
    used(tablet, minutes_ago=10)

    response = with_token(phone).get("/me/sessions")

    assert response.status_code == 200
    body = response.json()
    assert [s["label"] for s in body] == [
        "Firefox on the laptop",
        "Safari on the tablet",
        "Pulse for Android",
    ]
    assert all(set(s) == FIELDS for s in body)
    assert [s["current"] for s in body] == [False, False, True]


def test_each_session_shows_its_id_times_and_label(alice):
    laptop = services.start_session(alice, "Firefox on the laptop")
    session = session_of(laptop)

    (shown,) = with_token(laptop).get("/me/sessions").json()

    assert shown == {
        "id": str(session.pk),
        "label": "Firefox on the laptop",
        "created_at": session.created_at.isoformat().replace("+00:00", "Z"),
        "last_used_at": session.last_used_at.isoformat().replace("+00:00", "Z"),
        "expires_at": session.expires_at.isoformat().replace("+00:00", "Z"),
        "current": True,
    }


def test_the_list_shows_nobody_elses_sessions(alice, bob):
    laptop = services.start_session(alice)
    services.start_session(bob)
    services.start_session(bob)

    body = with_token(laptop).get("/me/sessions").json()

    assert [s["id"] for s in body] == [str(session_of(laptop).pk)]


def test_the_list_leaves_out_revoked_and_expired_sessions(alice):
    phone = services.start_session(alice)
    revoked = services.start_session(alice)
    Session.objects.filter(pk=session_of(revoked).pk).update(revoked_at=timezone.now())
    services.start_session(alice, now=timezone.now() - timedelta(days=31))

    body = with_token(phone).get("/me/sessions").json()

    assert [s["id"] for s in body] == [str(session_of(phone).pk)]


def test_the_list_is_one_query_after_the_token_check(alice):
    phone = services.start_session(alice)
    for _ in range(4):
        services.start_session(alice)
    client = with_token(phone)

    with CaptureQueriesContext(connection) as queries:
        assert len(client.get("/me/sessions").json()) == 5

    # The middleware leaves any organization's schema first; then the token's
    # session with its user, then the list.
    statements = [q["sql"] for q in queries if not q["sql"].startswith("SET ")]
    assert len(statements) == 2, statements
    assert all('FROM "sessions"' in sql for sql in statements), statements


def test_the_list_writes_nothing(alice):
    phone = services.start_session(alice)
    before = session_of(phone).last_used_at

    with_token(phone).get("/me/sessions")

    assert session_of(phone).last_used_at == before
    assert AccountEvent.objects.filter(action="logout").count() == 0


def test_no_cache_keeps_the_list(bob):
    response = with_token(services.start_session(bob, "Firefox")).get("/me/sessions")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


# DELETE /me/sessions/<id>


def test_ending_one_session_stops_its_tokens_and_keeps_the_others(alice):
    laptop, phone = services.start_session(alice), services.start_session(alice)

    response = with_token(phone).delete(f"/me/sessions/{session_of(laptop).pk}")

    assert response.status_code == 204
    assert response.content == b""
    assert with_token(laptop).get("/me/organizations").status_code == 401
    refreshed = TenantClient().post(
        "/token/refresh", {"refresh_token": laptop.refresh_token}
    )
    assert refreshed.status_code == 401
    assert with_token(phone).get("/me/organizations").status_code == 200
    assert [s["id"] for s in with_token(phone).get("/me/sessions").json()] == [
        str(session_of(phone).pk)
    ]


def test_ending_a_session_writes_one_logout_event(alice):
    laptop, phone = services.start_session(alice), services.start_session(alice)

    with_token(phone, REMOTE_ADDR="203.0.113.7").delete(
        f"/me/sessions/{session_of(laptop).pk}"
    )

    (event,) = AccountEvent.objects.filter(action="logout")
    assert event.user_id == alice.pk
    assert event.address == "203.0.113.7"


def test_the_current_session_may_be_ended(alice):
    phone = services.start_session(alice)
    client = with_token(phone)

    assert client.delete(f"/me/sessions/{session_of(phone).pk}").status_code == 204

    assert client.get("/me/sessions").status_code == 401


def test_someone_elses_session_answers_404_and_stays_open(alice, bob):
    phone = services.start_session(alice)
    bobs = services.start_session(bob)
    unknown = with_token(phone).delete(f"/me/sessions/{uuid.uuid4()}")

    response = with_token(phone).delete(f"/me/sessions/{session_of(bobs).pk}")

    assert response.status_code == unknown.status_code == 404
    assert response.json() == unknown.json() == {"detail": "Not found."}
    assert response.headers.get("Allow") is None
    assert session_of(bobs).revoked_at is None
    assert with_token(bobs).get("/me/organizations").status_code == 200
    assert not AccountEvent.objects.filter(action="logout").exists()


def test_an_ended_session_answers_404(alice):
    phone = services.start_session(alice)
    laptop = services.start_session(alice)
    old = services.start_session(alice, now=timezone.now() - timedelta(days=31))
    client = with_token(phone)
    assert client.delete(f"/me/sessions/{session_of(laptop).pk}").status_code == 204

    assert client.delete(f"/me/sessions/{session_of(laptop).pk}").status_code == 404
    assert client.delete(f"/me/sessions/{session_of(old).pk}").status_code == 404

    assert AccountEvent.objects.filter(action="logout").count() == 1


@pytest.mark.parametrize("not_an_id", ["1", "not-a-uuid", "../logout"])
def test_an_id_that_is_not_a_uuid_answers_404(alice, not_an_id):
    phone = services.start_session(alice)

    response = with_token(phone).delete(f"/me/sessions/{not_an_id}")

    assert response.status_code == 404
    assert session_of(phone).revoked_at is None


# Without a token


def test_the_list_and_ending_one_need_an_access_token(anon, alice):
    laptop = services.start_session(alice)

    listed = anon.get("/me/sessions")
    ended = anon.delete(f"/me/sessions/{session_of(laptop).pk}")

    assert listed.status_code == ended.status_code == 401
    assert session_of(laptop).revoked_at is None


def test_a_revoked_sessions_token_cannot_list_or_end_sessions(alice):
    laptop, phone = services.start_session(alice), services.start_session(alice)
    with_token(laptop).post("/logout")

    assert with_token(laptop).get("/me/sessions").status_code == 401
    ended = with_token(laptop).delete(f"/me/sessions/{session_of(phone).pk}")
    assert ended.status_code == 401
    assert session_of(phone).revoked_at is None
