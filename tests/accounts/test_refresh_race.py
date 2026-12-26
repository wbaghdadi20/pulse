"""Refreshes at the same moment, and revocations seen from another connection, each
on its own connection and thread, so what they write is committed: no test
transaction here, and the fixture deletes the account."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import services
from accounts.errors import InvalidRefreshToken
from accounts.models import AccountEvent, Session, User
from tests.conftest import delete_with_events, on_test_database

EMAIL = "racer@example.com"


@pytest.fixture
def racer(django_db_setup, django_db_blocker) -> Iterator[User]:
    """A committed account, deleted with its sessions and events before (a run cut
    short) and after."""
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        delete_with_events(User.objects.filter(email=EMAIL))
        try:
            yield User.objects.create_user(EMAIL)
        finally:
            delete_with_events(User.objects.filter(email=EMAIL))


def in_thread(work: Callable[[], Any], outcomes: list[str]) -> threading.Thread:
    def run() -> None:
        try:
            work()
            outcomes.append("new tokens")
        except InvalidRefreshToken:
            outcomes.append("401")
        except Exception as exc:
            outcomes.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def joined(*threads: threading.Thread) -> None:
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "a refresh never finished"


def wait_for_a_lock_wait() -> None:
    """Until another connection's claim of a refresh token waits on a row lock."""
    for _ in range(200):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND query LIKE '%%UPDATE refresh_tokens%%'"
            )
            if cursor.fetchone() == (1,):
                return
        time.sleep(0.025)
    raise AssertionError("the second refresh never waited for the first")


@pytest.fixture
def first_pauses_after_claiming(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """The first refresh to claim a token stops there, its transaction open, until
    `go` is set; `claimed` says it got there."""
    claimed, go = threading.Event(), threading.Event()
    real = services._rotate

    def rotate(*args: Any, **kwargs: Any) -> services.Issued:
        if not claimed.is_set():
            claimed.set()
            assert go.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(services, "_rotate", rotate)
    return claimed, go


def test_two_refreshes_with_one_token_at_once_give_one_new_tokens_one_401(
    racer, first_pauses_after_claiming
):
    """The second waits on the first's row lock, then finds the token used: a reuse."""
    claimed, go = first_pauses_after_claiming
    login = services.start_session(racer)
    outcomes: list[str] = []

    first = in_thread(lambda: services.refresh(login.refresh_token), outcomes)
    assert claimed.wait(10)
    second = in_thread(lambda: services.refresh(login.refresh_token), outcomes)
    wait_for_a_lock_wait()
    go.set()
    joined(first, second)

    assert sorted(outcomes) == ["401", "new tokens"]
    assert Session.objects.get(user=racer).revoked_at is not None
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "refresh_reused"]


def test_many_refreshes_with_one_token_at_once_give_one_200(racer):
    """Over HTTP, released together, without pausing anyone: exactly one 200, and
    the session ends once."""
    login = services.start_session(racer)
    barrier = threading.Barrier(5)
    statuses: list[int] = []

    def at_once() -> None:
        client = APIClient()
        barrier.wait()
        body = {"refresh_token": login.refresh_token}
        statuses.append(client.post("/token/refresh", body).status_code)

    joined(*(in_thread(at_once, []) for _ in range(5)))

    assert sorted(statuses) == [200, 401, 401, 401, 401]
    assert Session.objects.get(user=racer).revoked_at is not None
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "refresh_reused"]


def test_a_revocation_committed_during_a_refresh_wins(
    racer, first_pauses_after_claiming
):
    """The refresh read the session open, then it was revoked: no tokens, 401."""
    claimed, go = first_pauses_after_claiming
    login = services.start_session(racer)
    outcomes: list[str] = []

    refresh = in_thread(lambda: services.refresh(login.refresh_token), outcomes)
    assert claimed.wait(10)
    Session.objects.filter(user=racer).update(revoked_at=timezone.now())
    go.set()
    joined(refresh)

    assert outcomes == ["401"]
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert list(actions) == ["login"]


def test_a_revocation_committed_elsewhere_ends_the_access_token_here(racer):
    """As a second process sees it: revoked and committed on one connection, the
    token is refused on another."""
    login = services.start_session(racer)
    statuses: list[int] = []

    def call() -> None:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.access_token}")
        statuses.append(client.get("/me/organizations").status_code)

    joined(in_thread(call, []))
    Session.objects.filter(user=racer).update(revoked_at=timezone.now())
    joined(in_thread(call, []))

    assert statuses == [200, 401]


def test_a_logout_committed_on_one_connection_ends_the_token_on_another(racer):
    """As a second process sees it: logged out through one connection, the access
    token and the refresh token are refused through another."""
    login = services.start_session(racer)
    answers: list[int] = []

    def with_token(work: Callable[[APIClient], int]) -> Callable[[], None]:
        def call() -> None:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.access_token}")
            answers.append(work(client))

        return call

    organizations = with_token(lambda c: c.get("/me/organizations").status_code)
    joined(in_thread(organizations, []))
    joined(in_thread(with_token(lambda c: c.post("/logout").status_code), []))
    joined(in_thread(organizations, []))
    body = {"refresh_token": login.refresh_token}
    joined(
        in_thread(with_token(lambda c: c.post("/token/refresh", body).status_code), [])
    )

    assert answers == [200, 204, 401, 401]


def test_a_reuse_ends_the_session_even_with_atomic_requests(racer, monkeypatch):
    """With ATOMIC_REQUESTS on, the 401 would roll a request's transaction back:
    the refresh view is left out of it."""
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    login = services.start_session(racer)
    client = APIClient()
    body = {"refresh_token": login.refresh_token}
    assert client.post("/token/refresh", body).status_code == 200

    assert client.post("/token/refresh", body).status_code == 401

    assert Session.objects.get(user=racer).revoked_at is not None
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "refresh_reused"]


def test_a_wrong_password_is_recorded_even_with_atomic_requests(racer, monkeypatch):
    """The same for /login's login_failed and /reauth's reauth_failed: both views are
    left out of ATOMIC_REQUESTS, so the event commits although the answer is an error."""
    racer.set_password("the racer's passphrase")
    racer.save()
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    client = APIClient()
    wrong = {"email": EMAIL, "password": "a guess"}
    assert client.post("/login", wrong, format="json").status_code == 401
    issued = services.start_session(racer)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued.access_token}")

    assert (
        client.post("/reauth", {"password": "a guess"}, format="json").status_code
        == 403
    )

    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "login_failed", "reauth_failed"]


def test_a_refresh_committed_before_a_revocation_keeps_its_tokens_until_then(racer):
    """The other order: the refresh wins, and the revocation then ends its tokens."""
    login = services.start_session(racer)
    new = services.refresh(login.refresh_token)

    Session.objects.filter(user=racer).update(revoked_at=timezone.now())

    with pytest.raises(InvalidRefreshToken):
        services.refresh(new.refresh_token)
