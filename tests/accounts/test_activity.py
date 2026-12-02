"""GET /me/activity: the caller's own account events, newest first, paginated with
limit and offset."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import services
from accounts.models import AccountEvent, User
from tests.conftest import TenantClient, membership_of

pytestmark = pytest.mark.django_db

FIELDS = {"action", "address", "request_id", "at"}


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com", "a long passphrase of Bob's")


def client_of(user: User) -> TenantClient:
    client = TenantClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {services.start_session(user).access_token}"
    )
    return client


def event(user: User, action: str, minutes_ago: int, **fields) -> AccountEvent:
    return AccountEvent.objects.create(
        user=user,
        action=action,
        at=timezone.now() - timedelta(minutes=minutes_ago),
        **fields,
    )


def test_the_callers_events_newest_first_with_exactly_four_fields(bob):
    client = client_of(bob)  # writes a login, now
    event(bob, "login_failed", 30, address="192.0.2.10", request_id="guess-1")
    event(bob, "logout", 10, address="2001:db8::1", request_id="out-1")

    response = client.get("/me/activity")

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 3
    assert [e["action"] for e in body["results"]] == ["login", "logout", "login_failed"]
    assert all(set(e) == FIELDS for e in body["results"])
    assert body["results"][1] == {
        "action": "logout",
        "address": "2001:db8::1",
        "request_id": "out-1",
        "at": body["results"][1]["at"],
    }
    assert body["results"][2]["address"] == "192.0.2.10"


def test_only_the_callers_own_events(bob):
    alice = User.objects.create_user("alice@example.com")
    event(alice, "login", 1, address="198.51.100.66", request_id="alices")
    client = client_of(bob)

    body = client.get("/me/activity").json()

    assert body["count"] == 1
    assert "alices" not in str(body) and "198.51.100.66" not in str(body)


def test_the_same_events_whichever_organization_the_caller_is_in(bob, globex):
    membership_of(bob)
    with globex:
        membership_of(bob, globex)
    client = client_of(bob)

    outside = client.get("/me/activity").json()

    assert outside["count"] == 1
    assert client.get("/t/acme/me/activity").status_code == 404


def test_twenty_by_default_at_most_a_hundred(bob):
    for minutes in range(1, 131):
        event(bob, "login", minutes)
    client = client_of(bob)

    default = client.get("/me/activity").json()
    most = client.get("/me/activity?limit=500").json()

    assert default["count"] == most["count"] == 131
    assert len(default["results"]) == 20
    assert len(most["results"]) == 100
    assert default["next"].endswith("/me/activity?limit=20&offset=20")


def test_limit_and_offset_page_through_in_order(bob):
    for minutes in range(1, 6):
        event(bob, "logout", minutes, request_id=f"r{minutes}")
    client = client_of(bob)  # its login is the newest

    first = client.get("/me/activity?limit=2").json()
    second = client.get("/me/activity?limit=2&offset=2").json()
    last = client.get("/me/activity?limit=2&offset=4").json()

    ids = [e["request_id"] for page in (first, second, last) for e in page["results"]]
    assert ids == ["", "r1", "r2", "r3", "r4", "r5"]
    assert last["next"] is None


def test_events_at_the_same_moment_keep_one_order(bob):
    at = timezone.now()
    for n in range(3):
        AccountEvent.objects.create(user=bob, action="logout", at=at, request_id=f"{n}")
    client = client_of(bob)

    first = [e["request_id"] for e in client.get("/me/activity").json()["results"]]

    assert first[1:] == ["2", "1", "0"]


def test_reading_it_writes_nothing_and_costs_two_statements_after_the_token(bob):
    client = client_of(bob)
    event(bob, "logout", 1)
    before = AccountEvent.objects.count()

    with CaptureQueriesContext(connection) as queries:
        assert client.get("/me/activity").status_code == 200

    assert AccountEvent.objects.count() == before
    statements = [q["sql"] for q in queries if not q["sql"].startswith("SET ")]
    # The token's session and user, the count, the page.
    assert len(statements) == 3


def test_without_a_token_it_is_401(db):
    assert TenantClient().get("/me/activity").status_code == 401


def test_no_cache_keeps_it(bob):
    response = client_of(bob).get("/me/activity")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


def test_a_login_a_failure_a_reauth_and_a_logout_all_show_up(bob):
    anon = TenantClient(REMOTE_ADDR="203.0.113.5")
    body = {"email": "bob@example.com", "password": "not it"}
    assert anon.post("/login", body, format="json").status_code == 401
    body["password"] = "a long passphrase of Bob's"
    token = anon.post("/login", body, format="json").json()["access_token"]
    client = TenantClient(REMOTE_ADDR="203.0.113.5")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    reauth = client.post(
        "/reauth", {"password": "a long passphrase of Bob's"}, format="json"
    )
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {reauth.json()['access_token']}")

    actions = [e["action"] for e in client.get("/me/activity").json()["results"]]

    assert actions == ["reauth", "login", "login_failed"]
    assert client.post("/logout/all").status_code == 204
    events = services.activity(bob.pk)
    assert [e.action for e in events][:1] == ["logout"]
    assert {e.address for e in events} == {"203.0.113.5"}
