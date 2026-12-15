"""One code sent twice at the same moment, and two confirms at once, each on its own
connection and thread, so what they write is committed: no test transaction here,
and the fixture deletes the account (docs/adr/0056-mfa.md, races)."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db import connection
from django.utils import timezone

from accounts import challenge, enrolment, mfa, services, tasks, tokens
from accounts.errors import (
    ChallengeExpired,
    InvalidLoginCode,
    InvalidMfaCode,
    NoSecondFactor,
    WrongConfirmationCode,
)
from accounts.models import MfaFactor, MfaRecoveryCode, User
from tests.conftest import enrol, on_test_database, totp

EMAIL = "mfa-racer@example.com"
PASSWORD = "a long passphrase only the racer knows"
REFUSED = (InvalidLoginCode, InvalidMfaCode, NoSecondFactor, WrongConfirmationCode)


@pytest.fixture
def racer(django_db_setup, django_db_blocker, monkeypatch) -> Iterator[User]:
    """A committed account, deleted with its sessions, events and factor before (a
    run cut short) and after; its notices never queued."""
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *args: None)
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        User.objects.filter(email=EMAIL).delete()
        try:
            yield User.objects.create_user(EMAIL, PASSWORD)
        finally:
            User.objects.filter(email=EMAIL).delete()


@pytest.fixture
def first_pauses(monkeypatch) -> Callable[[Any, str], tuple[threading.Event, ...]]:
    """The first call of `module.name` to return stops there, its transaction
    open, until `go` is set; `done` says it got there."""

    def pause(module: Any, name: str) -> tuple[threading.Event, ...]:
        done, go = threading.Event(), threading.Event()
        real = getattr(module, name)

        def paused(*args: Any, **kwargs: Any) -> Any:
            answer = real(*args, **kwargs)
            if not done.is_set():
                done.set()
                assert go.wait(10)
            return answer

        monkeypatch.setattr(module, name, paused)
        return done, go

    return pause


def in_thread(work: Callable[[], Any], outcomes: list[str]) -> threading.Thread:
    def run() -> None:
        try:
            work()
            outcomes.append("in")
        except REFUSED:
            outcomes.append("refused")
        except ChallengeExpired:
            outcomes.append("expired")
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
    assert not any(thread.is_alive() for thread in threads), "a request never ended"


def wait_for_a_lock_wait() -> None:
    """Until another connection waits on a row lock in this database."""
    for _ in range(200):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone() == (1,):
                return
        time.sleep(0.025)
    raise AssertionError("the second never waited for the first")


def race(
    pause: tuple[threading.Event, ...],
    first: Callable[[], Any],
    second: Callable[[], Any],
) -> list[str]:
    done, go = pause
    outcomes: list[str] = []
    one = in_thread(first, outcomes)
    assert done.wait(10)
    two = in_thread(second, outcomes)
    wait_for_a_lock_wait()
    go.set()
    joined(one, two)
    return outcomes


def claims_of(user: User) -> tokens.Claims:
    return tokens.verify(services.start_session(user).access_token)


def test_one_code_at_two_reauths_at_once_lets_one_in(racer, first_pauses):
    """/reauth takes no person lock: the second's conditional UPDATE of the
    factor's last_step waits for the first's, then finds the step used."""
    enrol(racer)
    code = totp()
    one, two = claims_of(racer), claims_of(racer)

    outcomes = race(
        first_pauses(mfa, "spend"),
        lambda: services.reauth(racer, one, PASSWORD, code),
        lambda: services.reauth(racer, two, PASSWORD, code),
    )

    assert sorted(outcomes) == ["in", "refused"]


def test_one_recovery_code_at_two_reauths_at_once_works_once(racer, first_pauses):
    enrol(racer)
    code = mfa.normalized(mfa.new_recovery_codes(racer.pk, timezone.now())[0])
    one, two = claims_of(racer), claims_of(racer)

    outcomes = race(
        first_pauses(mfa, "spend"),
        lambda: services.reauth(racer, one, PASSWORD, code),
        lambda: services.reauth(racer, two, PASSWORD, code),
    )

    assert sorted(outcomes) == ["in", "refused"]


def test_two_confirms_at_once_confirm_once(racer, first_pauses):
    """The second, with the next step's code, waits for the person's lock, then
    finds no factor waiting."""
    secret = mfa.new_pending_factor(racer.pk, racer.email, timezone.now()).secret
    claims = claims_of(racer)

    outcomes = race(
        first_pauses(mfa, "confirm_pending"),
        lambda: enrolment.confirm(racer, claims.session_id, totp(secret)),
        lambda: enrolment.confirm(racer, claims.session_id, totp(secret, steps=1)),
    )

    assert sorted(outcomes) == ["in", "refused"]
    assert MfaFactor.objects.filter(user=racer).count() == 1


def test_one_code_at_two_logins_at_once_lets_one_in(racer, first_pauses):
    """The second waits for the person's lock, then finds the step used."""
    factor = enrol(racer)
    code = totp()
    one, two = (
        challenge.issue(racer, factor.pk, None),
        challenge.issue(racer, factor.pk, None),
    )

    outcomes = race(
        first_pauses(mfa, "spend"),
        lambda: services.login_with_code(one, code),
        lambda: services.login_with_code(two, code),
    )

    assert sorted(outcomes) == ["in", "refused"]


def test_one_code_at_a_login_and_a_reauth_at_once_lets_one_in(racer, first_pauses):
    """/reauth takes no person lock: the conditional UPDATE of the factor's
    last_step waits for the login's, then finds the step used."""
    factor = enrol(racer)
    code = totp()
    claims = claims_of(racer)

    outcomes = race(
        first_pauses(mfa, "spend"),
        lambda: services.login_with_code(challenge.issue(racer, factor.pk, None), code),
        lambda: services.reauth(racer, claims, PASSWORD, code),
    )

    assert sorted(outcomes) == ["in", "refused"]


def test_one_challenge_with_two_right_codes_at_once_lets_one_in(racer, first_pauses):
    """Both read the challenge before either spends it; the second waits for the
    person's lock, spends its own code, then finds the challenge spent: it rolls
    back, and its recovery code stays unused."""
    factor = enrol(racer)
    recovery_code = mfa.normalized(mfa.new_recovery_codes(racer.pk, timezone.now())[0])
    token = challenge.issue(racer, factor.pk, None)

    outcomes = race(
        first_pauses(mfa, "spend"),
        lambda: services.login_with_code(token, totp()),
        lambda: services.login_with_code(token, recovery_code),
    )

    assert sorted(outcomes) == ["expired", "in"]
    assert (
        MfaRecoveryCode.objects.filter(user=racer, used_at__isnull=True).count() == 10
    )
