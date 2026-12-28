"""Password resets under concurrency, each request on its own connection and thread,
so what it writes is committed: no test transaction here, and the fixture deletes the
account with its sessions, events and link. The lock order is the person's row, then
their link."""

import threading
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth import authenticate
from django.contrib.auth.hashers import Argon2PasswordHasher
from django.core import mail as django_mail
from django.db import connection, transaction
from django.utils import timezone

from accounts import password_reset, services, tasks
from accounts.errors import InvalidCredentials, InvalidResetToken
from accounts.models import PasswordReset, Session, User
from core import mail
from core.db import database_clock
from core.models import MailKind, OutgoingMail
from tests.accounts.test_password_reset_request import token_in
from tests.accounts.test_recovery_race import (
    joined,
    pause_once,
    wait_for_lock_waits,
)
from tests.conftest import on_test_database

EMAIL = "reset-racer@acme.example"
PASSWORD = "a long passphrase only the racer knows"
NEW_PASSWORD = "a new long passphrase the racer chose"
TOKEN = "a-reset-token-for-the-racer"
MINUTE = 1_800_000_000 - 1_800_000_000 % 60


@pytest.fixture
def racer(django_db_setup, django_db_blocker, monkeypatch) -> Iterator[User]:
    """A committed account with a live link, deleted before (a run cut short) and
    after; the per-email count's clock pinned; the notice never queued."""
    monkeypatch.setattr(services, "attempts_clock", lambda: MINUTE + 30)
    monkeypatch.setattr(tasks.send_password_notice, "delay", lambda *args: None)
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        User.objects.filter(email=EMAIL).delete()
        try:
            user = User.objects.create_user(EMAIL, PASSWORD)
            now = timezone.now()
            PasswordReset.objects.create(
                user=user,
                token_hash=password_reset.token_hash(TOKEN),
                created_at=now,
                expires_at=now + timedelta(minutes=30),
            )
            yield user
        finally:
            User.objects.filter(email=EMAIL).delete()


def in_thread(work: Any, outcomes: list[str]) -> threading.Thread:
    def run() -> None:
        try:
            work()
            outcomes.append("ok")
        except InvalidCredentials:
            outcomes.append("401")
        except InvalidResetToken:
            outcomes.append("400")
        except Exception as exc:
            outcomes.append(f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def reset() -> None:
    password_reset.reset_password(TOKEN, NEW_PASSWORD)


def test_two_confirms_with_one_link_set_one_password(racer, monkeypatch):
    """Both find the link; the first spends it under the person's lock; the second,
    once it gets the lock, deletes nothing."""
    locked, go = pause_once(monkeypatch, password_reset, "lock_person", after=True)
    outcomes: list[str] = []

    first = in_thread(reset, outcomes)
    assert locked.wait(10)
    second = in_thread(reset, outcomes)
    wait_for_lock_waits('FROM "users"')
    go.set()
    joined(first, second)

    assert sorted(outcomes) == ["400", "ok"]
    assert authenticate(email=EMAIL, password=NEW_PASSWORD) is not None
    assert not PasswordReset.objects.filter(user=racer).exists()


def test_a_login_with_the_old_password_racing_a_reset_opens_no_session(
    racer, monkeypatch
):
    """The login checked the old password just before the reset committed: under the
    person's lock it finds the password changed, and opens nothing."""
    checked, go = pause_once(monkeypatch, services, "authenticate", after=True)
    outcomes: list[str] = []

    login = in_thread(lambda: services.login(EMAIL, PASSWORD), outcomes)
    assert checked.wait(10)
    reset()
    go.set()
    joined(login)

    assert outcomes == ["401"]
    assert not Session.objects.filter(user=racer, revoked_at__isnull=True).exists()


def test_a_login_that_committed_before_the_reset_has_its_session_ended(racer):
    services.login(EMAIL, PASSWORD)

    reset()

    assert not Session.objects.filter(user=racer, revoked_at__isnull=True).exists()


def test_a_login_upgrading_the_old_hash_racing_a_reset_leaves_the_new_password(
    racer, monkeypatch
):
    """A hash made with older settings is re-hashed by the login that checks it. A
    reset committing between that check and the re-hash's write keeps its password:
    the write finds the hash changed, and the login opens nothing."""
    older = Argon2PasswordHasher()
    older.time_cost = 1
    User.objects.filter(pk=racer.pk).update(
        password=older.encode(PASSWORD, older.salt())
    )
    hashed, go = pause_once(monkeypatch, User, "set_password", after=True)
    outcomes: list[str] = []

    login = in_thread(lambda: services.login(EMAIL, PASSWORD), outcomes)
    assert hashed.wait(10)
    reset()
    go.set()
    joined(login)

    assert outcomes == ["401"]
    assert authenticate(email=EMAIL, password=NEW_PASSWORD) is not None
    assert authenticate(email=EMAIL, password=PASSWORD) is None
    assert not Session.objects.filter(user=racer, revoked_at__isnull=True).exists()


def test_two_logins_upgrading_the_old_hash_at_once_both_open_a_session(
    racer, monkeypatch
):
    """The second re-hash's write finds the first one's hash, made of the same
    password: the login keeps that hash and goes on instead of answering 401."""
    older = Argon2PasswordHasher()
    older.time_cost = 1
    User.objects.filter(pk=racer.pk).update(
        password=older.encode(PASSWORD, older.salt())
    )
    hashed, go = pause_once(monkeypatch, User, "set_password", after=True)
    outcomes: list[str] = []

    first = in_thread(lambda: services.login(EMAIL, PASSWORD), outcomes)
    assert hashed.wait(10)
    services.login(EMAIL, PASSWORD)
    go.set()
    joined(first)

    assert outcomes == ["ok"]
    assert Session.objects.filter(user=racer, revoked_at__isnull=True).count() == 2
    assert authenticate(email=EMAIL, password=PASSWORD) is not None


@pytest.fixture
def mailing(racer, settings) -> Iterator[None]:
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    try:
        yield
    finally:
        OutgoingMail.objects.filter(kind=MailKind.PASSWORD_RESET).delete()


def test_two_copies_of_one_message_at_once_mail_one_link_that_works(
    racer, mailing, monkeypatch
):
    """The copy runs while the relay still has the first one's mail."""
    asked_at = database_clock()
    outcomes: list[str] = []

    def attempt() -> None:
        assert password_reset.send_link(racer.pk, asked_at) is None

    at_the_relay, go = pause_once(monkeypatch, mail, "deliver", after=True)
    first = in_thread(attempt, outcomes)
    assert at_the_relay.wait(10)
    copy = in_thread(attempt, outcomes)
    joined(copy)
    go.set()
    joined(first)

    assert outcomes == ["ok", "ok"]
    (message,) = django_mail.outbox
    password_reset.confirm(token_in(message), NEW_PASSWORD)


def test_two_copies_waiting_for_the_same_lock_mail_one_link(racer, mailing):
    asked_at = database_clock()
    outcomes: list[str] = []

    def attempt() -> None:
        assert password_reset.send_link(racer.pk, asked_at) is None

    with transaction.atomic():
        services.lock_person(racer.pk)
        copies = [in_thread(attempt, outcomes) for _ in range(2)]
        wait_for_lock_waits('FROM "users"', 2)
    joined(*copies)

    assert outcomes == ["ok", "ok"]
    (message,) = django_mail.outbox
    password_reset.confirm(token_in(message), NEW_PASSWORD)
