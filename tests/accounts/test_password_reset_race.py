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
from django.db import connection
from django.utils import timezone

from accounts import password_reset, services, tasks
from accounts.errors import InvalidCredentials, InvalidResetToken
from accounts.models import PasswordReset, Session, User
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
    locked, go = pause_once(monkeypatch, password_reset, "_lock_person", after=True)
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


def test_a_login_that_committed_before_the_reset_has_its_session_ended(racer):
    services.login(EMAIL, PASSWORD)

    reset()

    assert not Session.objects.filter(user=racer, revoked_at__isnull=True).exists()
