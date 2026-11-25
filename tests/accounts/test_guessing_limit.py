"""Wrong passwords count per email on /login, from every address together, and per
session on /reauth: over PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE, 429 until the
minute ends, even with the right password. A wrong password on /login for an
existing account is a `login_failed` event."""

import threading
from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.auth import authenticate
from django.core.cache import caches

from accounts import services
from accounts.models import AccountEvent, User
from core.errors import TooManyAttemptsError
from tests.conftest import TenantClient, session_id_of

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only Bob knows"
# 30 s into a clock minute.
MINUTE = 1_800_000_000 - 1_800_000_000 % 60
T = MINUTE + 30


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com", PASSWORD)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Pins the per-email limit's clock at T; call it to move it."""

    def at(moment: float) -> None:
        monkeypatch.setattr(services, "attempts_clock", lambda: moment)

    at(T)
    return at


def log_in(email: str, password: str, n: int = 0, **extra):
    """A login from address 198.51.100.<n>: each n is a client of its own."""
    client = TenantClient(REMOTE_ADDR=f"198.51.100.{n}")
    return client.post(
        "/login", {"email": email, "password": password}, format="json", **extra
    )


def reauth(access_token: str, password: str):
    client = TenantClient(REMOTE_ADDR="203.0.113.9")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client.post("/reauth", {"password": password}, format="json")


def wrong_logins(email: str, count: int, first: int = 0) -> list[int]:
    return [log_in(email, f"guess {i}", n=first + i).status_code for i in range(count)]


def actions_of(user: User) -> list[str]:
    return list(
        AccountEvent.objects.filter(user=user)
        .order_by("at", "pk")
        .values_list("action", flat=True)
    )


def test_the_eleventh_wrong_login_from_eleven_addresses_is_429(bob, clock):
    codes = wrong_logins("bob@example.com", 11)

    assert codes == [401] * 10 + [429]


def test_over_the_limit_even_the_right_password_waits_for_the_minute(bob, clock):
    wrong_logins("bob@example.com", 10)

    response = log_in("bob@example.com", PASSWORD, n=50)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert response.json() == {
        "detail": "Request was throttled. Expected available in 30 seconds."
    }
    assert "login" not in actions_of(bob)


def test_the_next_minute_the_login_works(bob, clock):
    wrong_logins("bob@example.com", 11)

    clock(MINUTE + 60)

    assert log_in("bob@example.com", PASSWORD, n=60).status_code == 200


def test_the_right_password_does_not_count(bob, clock, settings):
    settings.PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE = 3

    codes = [
        log_in("bob@example.com", password, n=i).status_code
        for i, password in enumerate(
            ["wrong", "wrong", PASSWORD, PASSWORD, PASSWORD, "wrong", "wrong"]
        )
    ]

    assert codes == [401, 401, 200, 200, 200, 401, 429]


def test_another_case_of_the_email_is_the_same_count(bob, clock):
    wrong_logins("bob@example.com", 5)
    wrong_logins("BOB@Example.COM", 5, first=5)

    assert log_in(" Bob@example.com", PASSWORD, n=99).status_code == 429


def test_an_unknown_email_is_limited_the_same_and_records_nothing(db, clock):
    """Otherwise the 429 would tell which emails have an account."""
    codes = wrong_logins("nobody@example.com", 11)

    assert codes == [401] * 10 + [429]
    assert not AccountEvent.objects.exists()


def test_another_account_is_not_held_up(bob, clock):
    User.objects.create_user("walid@example.com", "walid's own passphrase")
    wrong_logins("bob@example.com", 11)

    response = log_in("walid@example.com", "walid's own passphrase", n=70)

    assert response.status_code == 200


def test_the_owners_open_sessions_are_unaffected(bob, clock):
    issued = services.start_session(bob)
    wrong_logins("bob@example.com", 11)

    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued.access_token}")
    assert client.get("/me/sessions").status_code == 200
    refreshed = TenantClient().post(
        "/token/refresh", {"refresh_token": issued.refresh_token}, format="json"
    )
    assert refreshed.status_code == 200


def test_the_limit_is_per_clock_minute_and_settable(bob, clock, settings):
    settings.PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE = 2

    assert wrong_logins("bob@example.com", 3) == [401, 401, 429]
    clock(MINUTE + 59)
    assert log_in("bob@example.com", PASSWORD, n=9).status_code == 429
    clock(MINUTE + 60)
    assert wrong_logins("bob@example.com", 3, first=10) == [401, 401, 429]


# /reauth: counted per session, apart from /login


@pytest.fixture
def one_address_may_retry(settings) -> None:
    """The per-address limit of 5 stays out of the way of these counts."""
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60


def test_the_eleventh_wrong_reauth_of_a_session_is_429(
    bob, clock, one_address_may_retry
):
    issued = services.start_session(bob)

    codes = [reauth(issued.access_token, f"guess {i}").status_code for i in range(11)]

    assert codes == [403] * 10 + [429]
    assert actions_of(bob) == ["login"] + ["reauth_failed"] * 10


def test_over_the_limit_reauth_is_429_even_with_the_right_password(
    bob, clock, one_address_may_retry
):
    issued = services.start_session(bob)
    for i in range(10):
        reauth(issued.access_token, f"guess {i}")

    response = reauth(issued.access_token, PASSWORD)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert "reauth" not in actions_of(bob)
    clock(MINUTE + 60)
    assert reauth(issued.access_token, PASSWORD).status_code == 200


def test_a_refresh_keeps_the_count_of_its_session(bob, clock, one_address_may_retry):
    """A refresh keeps the session id, so it cannot buy more guesses."""
    login = services.start_session(bob)
    first = [reauth(login.access_token, f"guess {i}").status_code for i in range(5)]
    refreshed = services.refresh(login.refresh_token)

    then = [reauth(refreshed.access_token, f"again {i}").status_code for i in range(6)]

    assert first + then == [403] * 10 + [429]


def test_a_login_flood_on_the_email_does_not_stop_the_owner_confirming(bob, clock):
    """Someone who knows Bob's email fails 10 times a minute: Bob can still confirm
    his password on his phone, and so end a thief's session."""
    thief = services.refresh(services.start_session(bob).refresh_token)
    phone = services.start_session(bob)
    assert wrong_logins("bob@example.com", 11) == [401] * 10 + [429]

    response = reauth(phone.access_token, PASSWORD)

    assert response.status_code == 200
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access_token']}")
    thief_id = session_id_of(thief.access_token)
    assert client.delete(f"/me/sessions/{thief_id}").status_code == 204


def test_a_thiefs_wrong_reauths_do_not_stop_the_owner_or_the_login(
    bob, clock, one_address_may_retry
):
    thief = services.refresh(services.start_session(bob).refresh_token)
    phone = services.start_session(bob)
    for i in range(11):
        reauth(thief.access_token, f"guess {i}")

    assert reauth(phone.access_token, PASSWORD).status_code == 200
    assert log_in("bob@example.com", PASSWORD, n=80).status_code == 200


def test_a_right_reauth_does_not_count(bob, clock, settings):
    settings.PULSE_AUTH_EMAIL_RATE_LIMIT_PER_MINUTE = 1
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
    issued = services.start_session(bob)

    codes = [reauth(issued.access_token, PASSWORD).status_code for _ in range(4)]

    assert codes == [200] * 4


# Attempts at once


def test_attempts_at_once_cannot_get_past_the_limit(clock):
    """Each attempt is counted before its password is checked."""
    allowed: list[bool] = []
    start = threading.Barrier(30)

    def attempt() -> None:
        start.wait()
        try:
            services._password_attempt(services._email_key("bob@example.com"))
        except TooManyAttemptsError:
            allowed.append(False)
        else:
            allowed.append(True)

    threads = [threading.Thread(target=attempt) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert allowed.count(True) == 10


def test_over_the_limit_no_password_is_checked(bob, clock, monkeypatch):
    issued = services.start_session(bob)
    wrong_logins("bob@example.com", 10)
    for i in range(10):
        reauth(issued.access_token, f"guess {i}")
    checked: list[str] = []
    check_password = User.check_password

    def counting_authenticate(**credentials: Any) -> Any:
        checked.append("login")
        return authenticate(**credentials)

    def counting_check_password(user: User, raw: str) -> bool:
        checked.append("reauth")
        return check_password(user, raw)

    monkeypatch.setattr("accounts.services.authenticate", counting_authenticate)
    monkeypatch.setattr(User, "check_password", counting_check_password)

    assert log_in("bob@example.com", PASSWORD, n=60).status_code == 429
    assert reauth(issued.access_token, PASSWORD).status_code == 429
    assert checked == []


# What is kept and logged


def test_the_counter_key_holds_a_hash_and_not_the_email(bob, clock):
    wrong_logins("Bob@example.com", 1)

    keys = list(caches["ratelimit"]._cache)  # type: ignore[attr-defined]
    email_keys = [key for key in keys if ":rl:email:" in key]
    assert len(email_keys) == 1
    assert "bob" not in email_keys[0].lower()
    assert all("example.com" not in key for key in keys)


def test_a_wrong_password_on_an_account_writes_login_failed(bob, clock):
    response = log_in("Bob@example.com", "a guess", n=7, HTTP_X_REQUEST_ID="guess-1")

    assert response.status_code == 401
    event = AccountEvent.objects.get(user=bob)
    assert event.action == "login_failed"
    assert event.address == "198.51.100.7"
    assert event.request_id == "guess-1"


def test_an_email_without_an_account_writes_nothing(bob, clock):
    log_in("nobody@example.com", "a guess")

    assert not AccountEvent.objects.exists()


def test_a_refused_attempt_is_not_a_login_failed(bob, clock):
    wrong_logins("bob@example.com", 12)

    assert actions_of(bob) == ["login_failed"] * 10


def test_no_log_line_holds_the_email_or_a_password(bob, clock, caplog):
    caplog.set_level("DEBUG")
    issued = services.start_session(bob)

    wrong_logins("bob@example.com", 11)
    reauth(issued.access_token, "a reauth guess")
    log_in("nobody@example.com", "a guess for nobody")

    lines = [f"{r.getMessage()} {vars(r)}".lower() for r in caplog.records]
    for secret in ("bob@example.com", "nobody@example.com", "guess", PASSWORD):
        assert not [line for line in lines if secret.lower() in line]
