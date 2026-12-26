"""At most 10 open sessions a person: a login that would make 11 ends the one unused
longest, in the login's transaction, which locks the person's row. A session used
within one access token's lifetime is spared, up to 20 open sessions."""

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import services
from accounts.errors import InvalidRefreshToken
from accounts.models import AccountEvent, Session, User
from tests.conftest import delete_with_events, on_test_database, session_id_of

PASSWORD = "correct horse battery"


def session_of(issued: services.Issued) -> Session:
    return Session.objects.get(pk=session_id_of(issued.access_token))


def open_sessions(user: User) -> int:
    now = timezone.now()
    return Session.objects.filter(
        user=user, revoked_at__isnull=True, expires_at__gt=now
    ).count()


def ten_used_in_turn(user: User) -> list[services.Issued]:
    """Ten sessions, used 1 to 10 hours ago: the first is the most recently used."""
    logins = [services.start_session(user) for _ in range(10)]
    for hours, login in enumerate(logins, start=1):
        Session.objects.filter(pk=session_of(login).pk).update(
            last_used_at=timezone.now() - timedelta(hours=hours)
        )
    return logins


@pytest.mark.django_db
class TestTheEleventhLogin:
    @pytest.fixture
    def alice(self) -> User:
        return User.objects.create_user("alice@example.com", PASSWORD)

    def test_ends_the_session_unused_longest(self, alice):
        logins = ten_used_in_turn(alice)
        # Opened first, but used most recently: not the one to go.
        Session.objects.filter(pk=session_of(logins[0]).pk).update(
            created_at=timezone.now() - timedelta(days=20)
        )

        services.start_session(alice)

        assert open_sessions(alice) == 10
        ended = Session.objects.get(user=alice, revoked_at__isnull=False)
        assert ended == session_of(logins[9])

    def test_over_http_answers_200_and_the_ended_sessions_tokens_stop(self, alice):
        logins = ten_used_in_turn(alice)
        client = APIClient()

        response = client.post(
            "/login", {"email": "alice@example.com", "password": PASSWORD}
        )

        assert response.status_code == 200
        unused_longest = logins[9]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {unused_longest.access_token}")
        assert client.get("/me/organizations").status_code == 401
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {logins[8].access_token}")
        assert client.get("/me/organizations").status_code == 200

    def test_a_refresh_of_the_ended_session_is_401_and_not_a_reuse(self, alice):
        logins = ten_used_in_turn(alice)
        services.start_session(alice)

        refreshed = APIClient().post(
            "/token/refresh", {"refresh_token": logins[9].refresh_token}
        )

        assert refreshed.status_code == 401
        actions = AccountEvent.objects.filter(user=alice).values_list(
            "action", flat=True
        )
        assert set(actions) == {"login"}

    def test_is_logged_with_the_user_and_the_ended_session(self, alice, caplog):
        logins = ten_used_in_turn(alice)
        caplog.set_level(logging.INFO, logger="accounts.services")

        services.start_session(alice)

        (line,) = [r for r in caplog.records if "limit" in r.getMessage()]
        assert line.levelname == "INFO"
        assert line.user_id == alice.pk
        assert line.session_id == str(session_of(logins[9]).pk)

    def test_a_session_a_logout_ended_meanwhile_keeps_its_own_end(
        self, alice, monkeypatch, caplog
    ):
        logins = ten_used_in_turn(alice)
        unused_longest = session_of(logins[9])
        logged_out_at = timezone.now() - timedelta(seconds=5)
        calls = []
        open_sessions_of = services._open_sessions_of

        def a_logout_commits_between_the_read_and_the_update(*args: Any) -> Any:
            calls.append(args)
            if len(calls) == 2:
                Session.objects.filter(pk=unused_longest.pk).update(
                    revoked_at=logged_out_at
                )
            return open_sessions_of(*args)

        monkeypatch.setattr(
            services,
            "_open_sessions_of",
            a_logout_commits_between_the_read_and_the_update,
        )
        caplog.set_level(logging.INFO, logger="accounts.services")

        services.start_session(alice)

        unused_longest.refresh_from_db()
        assert unused_longest.revoked_at == logged_out_at
        assert not [r for r in caplog.records if "limit" in r.getMessage()]

    def test_writes_no_event_but_the_login(self, alice):
        ten_used_in_turn(alice)

        services.start_session(alice)

        actions = AccountEvent.objects.filter(user=alice).values_list(
            "action", flat=True
        )
        assert list(actions) == ["login"] * 11

    def test_expired_and_revoked_sessions_do_not_count(self, alice):
        for _ in range(3):
            services.start_session(alice, now=timezone.now() - timedelta(days=31))
        revoked = services.start_session(alice)
        Session.objects.filter(pk=session_of(revoked).pk).update(
            revoked_at=timezone.now()
        )
        for _ in range(9):
            services.start_session(alice)

        services.start_session(alice)

        assert open_sessions(alice) == 10
        assert Session.objects.filter(revoked_at__isnull=False).count() == 1

    def test_another_persons_sessions_are_not_counted_or_ended(self, alice):
        bob = User.objects.create_user("bob@example.com")
        bobs = services.start_session(bob)
        Session.objects.filter(pk=session_of(bobs).pk).update(
            last_used_at=timezone.now() - timedelta(days=29)
        )
        for _ in range(10):
            services.start_session(alice)

        assert open_sessions(alice) == 10
        assert session_of(bobs).revoked_at is None

    def test_more_than_the_limit_already_open_leaves_exactly_the_limit(
        self, alice, monkeypatch
    ):
        """If the limit is lowered, the next login brings a person back under it."""
        logins = ten_used_in_turn(alice)
        monkeypatch.setattr(services, "MAX_SESSIONS", 3)

        services.start_session(alice)

        assert open_sessions(alice) == 3
        kept = set(
            Session.objects.filter(user=alice, revoked_at__isnull=True).values_list(
                "pk", flat=True
            )
        )
        assert {session_of(i).pk for i in logins[:2]} <= kept


@pytest.mark.django_db
class TestASessionInUse:
    @pytest.fixture
    def alice(self) -> User:
        return User.objects.create_user("alice@example.com")

    def test_a_session_whose_access_token_still_works_is_not_ended(
        self, alice, settings
    ):
        """Refreshed 13 minutes ago, then a script logs in every minute: the
        session is the one unused longest, and its token has 2 minutes left."""
        settings.PULSE_JWT_TTL_SECONDS = 900
        now = timezone.now()
        in_use = services.start_session(alice, now=now - timedelta(minutes=13))
        for minutes in range(9, 0, -1):
            services.start_session(alice, now=now - timedelta(minutes=minutes))

        services.start_session(alice, now=now)

        assert session_of(in_use).revoked_at is None
        assert open_sessions(alice) == 11
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {in_use.access_token}")
        assert client.get("/me/organizations").status_code == 200

    def test_once_its_access_token_has_expired_it_can_be_ended(self, alice, settings):
        now = timezone.now()
        ttl = timedelta(seconds=settings.PULSE_JWT_TTL_SECONDS)
        idle = services.start_session(alice, now=now - ttl)
        for minutes in range(9, 0, -1):
            services.start_session(alice, now=now - timedelta(minutes=minutes))

        services.start_session(alice, now=now)

        assert session_of(idle).revoked_at is not None
        assert open_sessions(alice) == 10

    def test_logins_in_one_token_lifetime_can_pass_the_limit_until_the_next(
        self, alice, settings
    ):
        now = timezone.now()
        for _ in range(12):
            services.start_session(alice, now=now)
        assert open_sessions(alice) == 12

        later = now + timedelta(seconds=settings.PULSE_JWT_TTL_SECONDS)
        services.start_session(alice, now=later)

        assert open_sessions(alice) == 10

    def test_past_20_even_a_session_in_use_is_ended(self, alice):
        now = timezone.now()
        logins = [
            services.start_session(alice, now=now - timedelta(seconds=s))
            for s in range(20, 0, -1)
        ]

        services.start_session(alice, now=now)

        assert open_sessions(alice) == 20
        assert session_of(logins[0]).revoked_at is not None

    def test_a_session_refreshed_meanwhile_is_spared(self, alice, monkeypatch):
        """Refreshes do not wait for the person's lock: one that commits between
        the login's ranking and its update keeps its session."""
        logins = ten_used_in_turn(alice)
        refreshed = session_of(logins[9])
        calls = []
        open_sessions_of = services._open_sessions_of

        def a_refresh_commits_between_the_read_and_the_update(*args: Any) -> Any:
            calls.append(args)
            if len(calls) == 2:
                Session.objects.filter(pk=refreshed.pk).update(
                    last_used_at=timezone.now()
                )
            return open_sessions_of(*args)

        monkeypatch.setattr(
            services,
            "_open_sessions_of",
            a_refresh_commits_between_the_read_and_the_update,
        )

        services.start_session(alice)

        refreshed.refresh_from_db()
        assert refreshed.revoked_at is None


# Logins at the same moment, each on its own connection and thread: no test
# transaction, and the fixture deletes the account.


@pytest.fixture
def crowd(django_db_setup, django_db_blocker) -> Iterator[User]:
    """A committed account of its own run, deleted with its sessions and events
    afterwards; repair_kept_test_database removes one a run cut short left."""
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        user = User.objects.create_user(f"crowd-{uuid.uuid4().hex}@example.com")
        try:
            yield user
        finally:
            delete_with_events(User.objects.filter(pk=user.pk))


def in_thread(work: Callable[[], Any], problems: list[str]) -> threading.Thread:
    def run() -> None:
        try:
            work()
        except Exception as exc:
            problems.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def joined(*threads: threading.Thread) -> None:
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "a login never finished"


@pytest.fixture
def no_token_in_use(settings) -> None:
    """No session holds an access token still in use: only the limit decides."""
    settings.PULSE_JWT_TTL_SECONDS = 0


def test_twelve_logins_at_once_leave_ten_open_sessions(crowd, no_token_in_use):
    barrier = threading.Barrier(12)
    problems: list[str] = []
    now = timezone.now()

    def log_in() -> None:
        barrier.wait()
        services.start_session(crowd, now=now)

    joined(*(in_thread(log_in, problems) for _ in range(12)))

    assert problems == []
    assert open_sessions(crowd) == 10
    assert Session.objects.filter(user=crowd).count() == 12


def test_a_second_login_waits_for_the_first_to_commit(
    crowd, monkeypatch, no_token_in_use
):
    """Nine open: the first login has counted them and stops before it inserts. The
    second waits on the person's row, then counts ten and ends one."""
    for _ in range(9):
        services.start_session(crowd)
    counted, go = threading.Event(), threading.Event()
    real = services._make_room

    def make_room(*args: Any, **kwargs: Any) -> list[Any]:
        ended = real(*args, **kwargs)
        if not counted.is_set():
            counted.set()
            assert go.wait(10)
        return ended

    monkeypatch.setattr(services, "_make_room", make_room)
    problems: list[str] = []

    first = in_thread(lambda: services.start_session(crowd), problems)
    assert counted.wait(10)
    second = in_thread(lambda: services.start_session(crowd), problems)
    wait_for_a_lock_wait()
    go.set()
    joined(first, second)

    assert problems == []
    assert open_sessions(crowd) == 10
    assert Session.objects.filter(user=crowd, revoked_at__isnull=False).count() == 1


def wait_for_a_lock_wait() -> None:
    """Until another connection's lock of a person's row waits for the first's."""
    for _ in range(200):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND query LIKE '%%FROM \"users\"%%FOR NO KEY UPDATE%%'"
            )
            if cursor.fetchone() == (1,):
                return
        time.sleep(0.025)
    raise AssertionError("the second login never waited for the first")


def test_a_lock_on_the_person_does_not_hold_up_their_other_writes(crowd):
    """FOR NO KEY UPDATE: a refresh's reuse event, which references the person, is
    not held up by a login in progress."""
    login = services.start_session(crowd)
    services.refresh(login.refresh_token)
    holding, done = threading.Event(), threading.Event()
    problems: list[str] = []

    def hold_the_lock() -> None:
        with transaction.atomic():
            services.lock_person(crowd.pk)
            holding.set()
            assert done.wait(10)

    holder = in_thread(hold_the_lock, problems)
    assert holding.wait(10)
    started = time.monotonic()
    reuse = in_thread(lambda: refresh_ignoring_401(login.refresh_token), problems)
    joined(reuse)
    done.set()
    joined(holder)

    assert time.monotonic() - started < 5
    assert problems == []
    assert AccountEvent.objects.filter(user=crowd, action="refresh_reused").exists()


def refresh_ignoring_401(refresh_token: str) -> None:
    try:
        services.refresh(refresh_token)
    except InvalidRefreshToken:
        pass
