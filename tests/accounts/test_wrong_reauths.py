"""The 10th wrong password in a row at /reauth ends the session it was typed in
(docs/adr/0030-sessions.md). The count is on the session's row, so the last tests race
on connections of their own."""

import logging
import threading
from collections.abc import Iterator

import pytest
from django.db import connection, transaction
from django.utils import timezone

from accounts import services, tokens
from accounts.errors import CodeRequired, InvalidMfaCode, InvalidPassword, SessionEnded
from accounts.models import AccountEvent, Session, User
from tests.accounts.conftest import MINUTE, PASSWORD
from tests.conftest import TenantClient, enrol, on_test_database, session_id_of, totp


def reauth(access_token: str, password: str = PASSWORD, **body: str):
    client = TenantClient(REMOTE_ADDR="203.0.113.7")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client.post("/reauth", {"password": password, **body}, format="json")


def is_open(issued: services.Issued) -> bool:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issued.access_token}")
    return client.get("/me/sessions").status_code == 200


def session_of(issued: services.Issued) -> Session:
    return Session.objects.get(pk=session_id_of(issued.access_token))


def after_wrong(user: User, count: int) -> services.Issued:
    issued = services.start_session(user)
    Session.objects.filter(pk=session_of(issued).pk).update(failed_reauths=count)
    return issued


def actions_of(user: User) -> list[str]:
    events = AccountEvent.objects.filter(user=user).order_by("at", "pk")
    return list(events.values_list("action", flat=True))


@pytest.mark.django_db
class TestInARow:
    @pytest.fixture(autouse=True)
    def no_limit_in_the_way(self, settings) -> None:
        settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
        settings.PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE = 60

    def test_the_tenth_ends_the_session_and_answers_as_any_wrong_password(self, bob):
        stolen, phone = services.start_session(bob), services.start_session(bob)

        answers = [reauth(stolen.access_token, f"guess {i}") for i in range(10)]

        assert {a.status_code for a in answers} == {403}
        assert {a.content for a in answers} == {
            b'{"detail":"Wrong password.","code":"invalid_password"}'
        }
        assert not is_open(stolen)
        refreshed = TenantClient().post(
            "/token/refresh", {"refresh_token": stolen.refresh_token}
        )
        assert refreshed.status_code == 401
        assert is_open(phone)

    def test_the_ending_is_recorded_once_with_its_address(self, bob):
        issued = after_wrong(bob, 9)

        reauth(issued.access_token, "guess")
        reauth(issued.access_token, "guess")

        assert actions_of(bob) == ["login", "reauth_failed", "reauth_session_ended"]
        ending = AccountEvent.objects.get(action="reauth_session_ended")
        assert ending.address == "203.0.113.7"

    def test_the_ending_is_logged_once_with_the_user_and_session(self, bob, caplog):
        issued = after_wrong(bob, 8)
        caplog.set_level(logging.INFO, logger="accounts.services")

        reauth(issued.access_token, "guess")
        reauth(issued.access_token, "guess")

        (line,) = [r for r in caplog.records if r.name == "accounts.services"]
        assert line.levelno == logging.WARNING
        assert line.user_id == bob.pk
        assert line.session_id == str(session_of(issued).pk)

    def test_a_right_password_between_them_starts_the_count_again(self, bob):
        issued = services.start_session(bob)

        for _ in range(2):
            for i in range(9):
                assert reauth(issued.access_token, f"guess {i}").status_code == 403
            assert reauth(issued.access_token).status_code == 200

        assert is_open(issued)
        assert session_of(issued).failed_reauths == 0

    @pytest.mark.parametrize("code", [None, "000000"], ids=["no code", "wrong code"])
    def test_a_right_password_counts_as_one_even_if_its_code_does_not(self, bob, code):
        enrol(bob)
        issued = after_wrong(bob, 9)
        body = {} if code is None else {"code": code}

        assert reauth(issued.access_token, **body).status_code in (400, 403)
        assert reauth(issued.access_token, "guess").status_code == 403

        assert is_open(issued)
        assert session_of(issued).failed_reauths == 1

    def test_a_wrong_code_is_not_a_wrong_password(self, bob):
        enrol(bob)
        issued = services.start_session(bob)

        reauth(issued.access_token, code=totp(steps=5))

        assert session_of(issued).failed_reauths == 0

    def test_a_refresh_does_not_start_the_count_again(self, bob):
        issued = after_wrong(bob, 9)
        refreshed = services.refresh(issued.refresh_token)

        reauth(refreshed.access_token, "guess")

        assert not is_open(refreshed)

    def test_wrong_logins_do_not_count(self, bob):
        issued = after_wrong(bob, 9)

        TenantClient().post("/login", {"email": bob.email, "password": "guess"})

        assert session_of(issued).failed_reauths == 9

    def test_the_count_goes_on_from_one_minute_to_the_next(self, bob, clock, settings):
        settings.PULSE_WRONG_PASSWORD_LIMIT_PER_MINUTE = 6
        clock(MINUTE)
        issued = services.start_session(bob)
        first = [reauth(issued.access_token, "guess").status_code for _ in range(7)]

        clock(MINUTE + 60)
        then = [reauth(issued.access_token, "guess").status_code for _ in range(5)]

        assert first == [403] * 6 + [429]
        assert then == [403] * 4 + [401]


@pytest.mark.django_db
def test_a_session_the_previous_release_opens_has_no_wrong_password_yet(bob):
    """Its INSERT does not name the column."""
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO sessions"
            " (id, user_id, label, created_at, last_used_at, expires_at)"
            " VALUES (gen_random_uuid(), %s, '', %s, %s, %s)",
            [bob.pk, now, now, now],
        )

    assert Session.objects.get(user=bob).failed_reauths == 0


@pytest.mark.django_db
class TestOnceTheSessionHasEnded:
    """A guess let in before the ending and checked after it: a right one must not
    answer otherwise than a wrong one."""

    def claims_of_an_ended_session(self, user: User) -> tokens.Claims:
        issued = services.start_session(user)
        claims = tokens.verify(issued.access_token)
        Session.objects.filter(user=user).update(revoked_at=timezone.now())
        return claims

    @pytest.mark.parametrize("password", ["guess", PASSWORD], ids=["wrong", "right"])
    @pytest.mark.parametrize("code", [None, "000000"], ids=["no code", "a code"])
    @pytest.mark.parametrize("enrolled", [True, False], ids=["mfa", "no mfa"])
    def test_every_guess_answers_the_same(self, bob, password, code, enrolled):
        if enrolled:
            enrol(bob)
        claims = self.claims_of_an_ended_session(bob)

        with pytest.raises(SessionEnded):
            services.reauth(bob, claims, password, code)

        assert "reauth" not in actions_of(bob)


# Guesses at the same moment, each on its own connection and thread


@pytest.fixture
def racer(django_db_setup, django_db_blocker) -> Iterator[User]:
    """A committed account, deleted with its sessions and events before (a run cut
    short) and after."""
    email = "reauth-racer@example.com"
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        User.objects.filter(email=email).delete()
        try:
            yield User.objects.create_user(email, PASSWORD)
        finally:
            User.objects.filter(email=email).delete()


def at_once(user: User, issued: services.Issued, passwords: list[str]) -> list[str]:
    """What each answered, in the order they finished. All are let in, and their
    passwords checked, before the first one is counted."""
    claims = tokens.verify(issued.access_token)
    ready = threading.Barrier(len(passwords) + 1)
    outcomes: list[str] = []

    def guess(password: str) -> None:
        try:
            ready.wait(10)
            services.reauth(user, claims, password)
            outcomes.append("confirmed")
        except (CodeRequired, InvalidMfaCode, InvalidPassword, SessionEnded) as exc:
            outcomes.append(type(exc).__name__)
        except Exception as exc:
            outcomes.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    with transaction.atomic():
        Session.objects.select_for_update().get(pk=session_of(issued).pk)
        threads = [threading.Thread(target=guess, args=(p,)) for p in passwords]
        for thread in threads:
            thread.start()
        ready.wait(10)
        wait_for_lock_waits(len(passwords))
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "a guess never finished"
    return outcomes


def wait_for_lock_waits(count: int) -> None:
    pause = threading.Event()
    for _ in range(400):
        with connection.cursor() as cursor:
            # Inside a transaction Postgres keeps showing the first answer.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND query LIKE 'UPDATE \"sessions\"%%'"
            )
            row = cursor.fetchone()
        if row == (count,):
            return
        pause.wait(0.025)
    raise AssertionError("the guesses never waited for the session's row")


def test_two_wrong_at_once_after_nine_end_the_session_once(racer):
    issued = after_wrong(racer, 9)

    outcomes = at_once(racer, issued, ["guess 1", "guess 2"])

    assert sorted(outcomes) == ["InvalidPassword", "SessionEnded"]
    assert session_of(issued).revoked_at is not None
    assert sorted(actions_of(racer)) == [
        "login",
        "reauth_failed",
        "reauth_failed",
        "reauth_session_ended",
    ]


def test_wrong_ones_at_once_are_each_counted(racer):
    issued = after_wrong(racer, 0)

    outcomes = at_once(racer, issued, [f"guess {i}" for i in range(4)])

    assert outcomes == ["InvalidPassword"] * 4
    assert session_of(issued).failed_reauths == 4
