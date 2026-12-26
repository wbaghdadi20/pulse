"""Recovery proofs under concurrency, each request on its own connection and thread,
so what it writes is committed: no test transaction here, and the fixture deletes the
account with its proofs and events. The lock order is the person's row, then their
proofs."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.core.cache import caches
from django.db import connection, transaction

from accounts import recovery, services
from accounts.errors import InvalidCredentials
from accounts.models import AccountEvent, RecoveryProof, User
from core.errors import TooManyAttemptsError
from orgs.models import OperatorEvent
from tests.conftest import delete_with_events, on_test_database

EMAIL = "recovery-racer@acme.example"
PASSWORD = "a long passphrase only the racer knows"
MINUTE = 1_800_000_000 - 1_800_000_000 % 60


@pytest.fixture
def racer(django_db_setup, django_db_blocker, monkeypatch) -> Iterator[User]:
    """A committed account, deleted with its proofs, sessions and events before (a run
    cut short) and after; the per-email count's clock pinned."""
    monkeypatch.setattr(services, "attempts_clock", lambda: MINUTE + 30)
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        forget_racer()
        try:
            yield User.objects.create_user(EMAIL, PASSWORD)
        finally:
            forget_racer()


def forget_racer() -> None:
    """The account, and the operator events of its proofs."""
    for pk in User.objects.filter(email=EMAIL).values_list("pk", flat=True):
        delete_with_events(OperatorEvent.objects.filter(changes__user_id=pk))
    delete_with_events(User.objects.filter(email=EMAIL))


def in_thread(work: Callable[[], Any], outcomes: list[str]) -> threading.Thread:
    def run() -> None:
        try:
            work()
            outcomes.append("ok")
        except InvalidCredentials:
            outcomes.append("401")
        except TooManyAttemptsError:
            outcomes.append("429")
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
    assert not any(thread.is_alive() for thread in threads), "one never finished"


def wait_for_lock_waits(query: str, count: int = 1) -> None:
    """Until `count` other connections running `query` wait on a lock."""
    for _ in range(400):
        with connection.cursor() as cursor:
            # Inside a transaction, Postgres keeps the first read of the view.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND query LIKE %s",
                [f"%{query}%"],
            )
            if cursor.fetchone() == (count,):
                return
        time.sleep(0.025)
    raise AssertionError(f"never {count} waiting on a lock in {query!r}")


def log_in(password: str, proof: str) -> Callable[[], Any]:
    return lambda: services.login(EMAIL, password, recovery_proof=proof)


def issue() -> str:
    return recovery.issue(EMAIL, "Ops Carol", "carol").proof


def fill_the_email_count() -> None:
    for _ in range(10):
        services._password_attempt(services._email_key(EMAIL))


def pause_once(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, after: bool
) -> tuple[threading.Event, threading.Event]:
    """The first call of owner.name stops (before or after doing its work) until `go`
    is set; `reached` says it got there. Later calls run as they are."""
    reached, go = threading.Event(), threading.Event()
    real = getattr(owner, name)

    def paused(*args: Any, **kwargs: Any) -> Any:
        first = not reached.is_set()
        if first and not after:
            reached.set()
            assert go.wait(10)
        result = real(*args, **kwargs)
        if first and after:
            reached.set()
            assert go.wait(10)
        return result

    monkeypatch.setattr(owner, name, paused)
    return reached, go


def test_five_at_once_check_at_most_three_passwords_past_the_count(racer):
    """All five claims wait on one lock of the proof's row; each checks attempts < 3
    again on the row the one before it left."""
    proof = issue()
    outcomes: list[str] = []
    with transaction.atomic():
        list(RecoveryProof.objects.select_for_update().filter(user=racer))
        threads = [in_thread(log_in(f"wrong {i}", proof), outcomes) for i in range(5)]
        wait_for_lock_waits("UPDATE recovery_proofs", count=5)
    joined(*threads)

    assert outcomes == ["401"] * 5
    assert RecoveryProof.objects.get(user=racer).attempts == 3
    # The two that found the proof used up were ordinary logins: they counted.
    key = services._email_key(EMAIL)
    assert caches["ratelimit"].get(f"rl:{key}:{MINUTE // 60}") == 2


def test_two_right_logins_with_one_proof_make_one_recovery_login(racer, monkeypatch):
    """Both claim it; the first spends it under the person's lock; the second, once it
    gets the lock, finds it used: an ordinary login, which the flood holds at 429."""
    proof = issue()
    fill_the_email_count()
    locked, go = pause_once(monkeypatch, recovery, "spend", after=False)
    outcomes: list[str] = []

    first = in_thread(log_in(PASSWORD, proof), outcomes)
    assert locked.wait(10)
    second = in_thread(log_in(PASSWORD, proof), outcomes)
    wait_for_lock_waits('FROM "users"')
    go.set()
    joined(first, second)

    assert sorted(outcomes) == ["429", "ok"]
    row = RecoveryProof.objects.get(user=racer)
    assert row.used_at is not None
    assert row.attempts == 2
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "recovery_issued", "recovery_login"]


def test_issuing_while_a_recovery_login_commits_does_not_deadlock(racer, monkeypatch):
    """The login holds the person's row and the proof's; the issue waits for the
    person's row first, so no cycle. Then it ends nothing (the proof is used) and
    makes a new one."""
    proof = issue()
    spent, go = pause_once(monkeypatch, recovery, "spend", after=True)
    outcomes: list[str] = []

    login = in_thread(log_in(PASSWORD, proof), outcomes)
    assert spent.wait(10)
    issuing = in_thread(issue, outcomes)
    wait_for_lock_waits('FROM "users"')
    go.set()
    joined(login, issuing)

    assert outcomes == ["ok", "ok"]
    used, new = RecoveryProof.objects.filter(user=racer).order_by("pk")
    assert used.used_at is not None and used.ended_at is None
    assert new.used_at is None and new.ended_at is None


def test_a_proof_ended_after_its_claim_gives_an_ordinary_login(racer, monkeypatch):
    """The operator issues a new proof between the login's claim and its spend: the
    spend finds the claimed one ended, and the login goes on as an ordinary one."""
    proof = issue()
    checked, go = pause_once(monkeypatch, services, "authenticate", after=True)
    outcomes: list[str] = []

    login = in_thread(log_in(PASSWORD, proof), outcomes)
    assert checked.wait(10)
    issue()
    go.set()
    joined(login)

    assert outcomes == ["ok"]
    old, new = RecoveryProof.objects.filter(user=racer).order_by("pk")
    assert (old.attempts, old.used_at) == (1, None)
    assert old.ended_at is not None
    assert new.used_at is None and new.ended_at is None
    actions = AccountEvent.objects.filter(user=racer).values_list("action", flat=True)
    assert sorted(actions) == ["login", "recovery_issued", "recovery_issued"]


def test_two_operators_at_once_leave_one_live_proof(racer, monkeypatch):
    """The second waits for the person's row, then ends the first's proof, which
    committed meanwhile, and adds its own."""
    ended, go = pause_once(monkeypatch, recovery, "_end_live", after=True)
    outcomes: list[str] = []

    first = in_thread(issue, outcomes)
    assert ended.wait(10)
    second = in_thread(issue, outcomes)
    wait_for_lock_waits('FROM "users"')
    go.set()
    joined(first, second)

    assert outcomes == ["ok", "ok"]
    rows = RecoveryProof.objects.filter(user=racer)
    assert rows.count() == 2
    assert rows.filter(used_at__isnull=True, ended_at__isnull=True).count() == 1
