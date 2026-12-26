"""One code sent twice at the same moment, two confirms at once, and an old
factor's proof during a replacement, each on its own connection and thread, so what they write is committed: no test transaction here,
and the fixture deletes the account (docs/adr/0056-mfa.md, races)."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db import connection
from django.utils import timezone

from accounts import challenge, enrolment, mfa, services, tasks, tokens
from accounts.authentication import Access
from accounts.errors import (
    ChallengeExpired,
    InvalidLoginCode,
    InvalidMfaCode,
    NoSecondFactor,
    ReauthRequired,
    WrongConfirmationCode,
)
from accounts.models import MfaFactor, MfaRecoveryCode, Session, User
from orgs.policy import SecondFactor
from tests.conftest import delete_with_events, enrol, on_test_database, totp

EMAIL = "mfa-racer@example.com"
PASSWORD = "a long passphrase only the racer knows"
REFUSED = (
    InvalidLoginCode,
    InvalidMfaCode,
    NoSecondFactor,
    ReauthRequired,
    WrongConfirmationCode,
)


@pytest.fixture
def racer(django_db_setup, django_db_blocker, monkeypatch) -> Iterator[User]:
    """A committed account, deleted with its sessions, events and factor before (a
    run cut short) and after; its notices never queued."""
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *args: None)
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        delete_with_events(User.objects.filter(email=EMAIL))
        try:
            yield User.objects.create_user(EMAIL, PASSWORD)
        finally:
            delete_with_events(User.objects.filter(email=EMAIL))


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


def wait_for_a_lock_wait(second: threading.Thread) -> None:
    """Until another connection waits on a row lock in this database, or the second
    ended without waiting: then the outcomes say what that cost."""
    for _ in range(200):
        if not second.is_alive():
            return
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
    wait_for_a_lock_wait(two)
    go.set()
    joined(one, two)
    return outcomes


def claims_of(user: User) -> tokens.Claims:
    return tokens.verify(services.start_session(user).access_token)


def proven_access(user: User) -> Access:
    claims = tokens.verify(services.start_session(user, proven=True).access_token)
    return Access(claims, None, SecondFactor.PROVEN)


def test_one_code_at_two_reauths_at_once_lets_one_in(racer, first_pauses):
    """The second waits for the person's lock, then finds the step used."""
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
    access = Access(claims_of(racer), None, SecondFactor.NOT_ENROLLED)

    outcomes = race(
        first_pauses(mfa, "confirm_pending"),
        lambda: enrolment.confirm(racer, access, totp(secret)),
        lambda: enrolment.confirm(racer, access, totp(secret, steps=1)),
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
    """The reauth waits for the person's lock, then finds the step used."""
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


def test_an_old_recovery_code_during_a_replacement_proves_nothing(racer, first_pauses):
    """The reauth waits for the person's lock until the replacement commits, then
    finds its code gone: no session is proven by the old factor's code after the
    new one was confirmed."""
    enrol(racer)
    old_code = mfa.normalized(mfa.new_recovery_codes(racer.pk, timezone.now())[0])
    replacing, other = proven_access(racer), claims_of(racer)
    secret = mfa.new_pending_factor(racer.pk, racer.email, timezone.now()).secret

    outcomes = race(
        first_pauses(mfa, "confirm_pending"),
        lambda: enrolment.confirm(racer, replacing, totp(secret)),
        lambda: services.reauth(racer, other, PASSWORD, old_code),
    )

    assert sorted(outcomes) == ["in", "refused"]
    session = mfa.with_second_factor(Session.objects.filter(pk=other.session_id))
    assert mfa.state_of(session.get()) is SecondFactor.NOT_PROVEN


@pytest.fixture
def replacement(racer) -> tuple[Access, str, list[list[str]]]:
    """A replacement waiting to be confirmed by a proven session (its access, the new
    secret, and where the confirm puts its recovery codes)."""
    enrol(racer)
    replacing = proven_access(racer)
    secret = mfa.new_pending_factor(racer.pk, racer.email, timezone.now()).secret
    return replacing, secret, []


def test_new_recovery_codes_from_a_session_the_replacement_unproves_are_refused(
    racer, first_pauses, replacement
):
    """The other session was proven by the old factor when its request was let in;
    under the person's lock, after the confirm commits, it is not."""
    replacing, secret, confirmed = replacement
    other = proven_access(racer)

    outcomes = race(
        first_pauses(mfa, "confirm_pending"),
        lambda: confirmed.append(enrolment.confirm(racer, replacing, totp(secret))),
        lambda: enrolment.replace_recovery_codes(racer, other),
    )

    assert sorted(outcomes) == ["in", "refused"]
    [codes] = confirmed
    assert mfa.spend(racer.pk, mfa.normalized(codes[0])) is mfa.Used.RECOVERY_CODE


def test_removing_the_factor_from_a_session_the_replacement_unproves_is_refused(
    racer, first_pauses, replacement
):
    replacing, secret, _ = replacement
    other = proven_access(racer)

    outcomes = race(
        first_pauses(mfa, "confirm_pending"),
        lambda: enrolment.confirm(racer, replacing, totp(secret)),
        lambda: enrolment.remove(racer, other),
    )

    assert sorted(outcomes) == ["in", "refused"]
    assert mfa.is_enrolled(racer.pk)
    session = mfa.with_second_factor(
        Session.objects.filter(pk=replacing.claims.session_id, revoked_at__isnull=True)
    )
    assert mfa.state_of(session.get()) is SecondFactor.PROVEN
