"""A worker's statement stuck on a lock ends by itself (docs/adr/0069). On connections
opened as a worker's are, so outside the tests' own transaction."""

import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from typing import Any

import pytest
from celery.signals import worker_init
from django.db import DatabaseError, connection, connections, transaction

from config import celery as celery_app
from core.db import database_clock, timed_out
from monitors import claims, incident_rules, tasks
from monitors.models import Alert, Check, Incident, Monitor
from monitors.verdict import Observation
from orgs.models import Organization
from orgs.purge import Summary
from orgs.tasks import purge_deleted
from tests.conftest import as_the_worker, create_monitor


def shown(setting: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(f"SHOW {setting}")
        value: str = cursor.fetchone()[0]
    return value


@pytest.fixture
def as_a_worker_process() -> Iterator[None]:
    """Connections opened as a worker's are, once Celery said it started."""
    options = connections.settings["default"]["OPTIONS"]
    before = dict(options)
    celery_app.bound_statements()
    connection.close()
    yield
    connection.close()
    options.clear()
    options.update(before)


def test_a_worker_s_connection_bounds_its_statements(committed, as_a_worker_process):
    assert shown("statement_timeout") == "10s"
    assert shown("jit") == "off", "the settings' own options were lost"


@pytest.mark.parametrize(
    ("task", "work"),
    [
        (tasks.roll_up_checks, "monitors.rollup.hourly"),
        (purge_deleted, "orgs.purge.run"),
    ],
)
@pytest.mark.starts_in_public
def test_the_roll_up_and_the_purge_have_an_hour(
    committed, as_a_worker_process, monkeypatch, task, work
):
    seen: set[str] = set()

    def look() -> Any:
        seen.add(shown("statement_timeout"))
        return Summary(off=False) if task is purge_deleted else (0, 0, 0, 0, 0)

    monkeypatch.setattr(work, look)

    as_the_worker(task, "public")

    assert seen == {"1h"}


@pytest.fixture
def after_a_second(committed, as_a_worker_process, monkeypatch) -> None:
    """The statement timeout, shortened."""
    monkeypatch.setattr(celery_app, "STATEMENT_TIMEOUT_S", 1)
    celery_app.bound_statements()
    connection.close()


@contextmanager
def held_by_another(org: Organization, lock: str) -> Iterator[None]:
    """Another connection holds what `lock` takes."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with org, transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(lock)
                taken.set()
                done.wait(20)
        finally:
            connection.close()

    other = threading.Thread(target=hold)
    other.start()
    try:
        assert taken.wait(5)
        yield
    finally:
        done.set()
        other.join()


ROW = "SELECT id FROM monitors FOR NO KEY UPDATE"
TABLE = "LOCK TABLE monitors IN ACCESS EXCLUSIVE MODE"
INCIDENTS = "LOCK TABLE incidents IN SHARE MODE"


def test_a_check_stuck_before_its_start_leaves_its_monitor_due(
    committed, after_a_second, fake_check
):
    monitor = create_monitor(None, name="daily", interval_s=86_400)
    (slot,) = claims.claim_due().slots

    with held_by_another(committed, ROW), pytest.raises(DatabaseError) as raised:
        tasks._check_in_its_slot(monitor.pk, claimed=True)

    assert timed_out(raised.value)
    assert fake_check.calls == []
    later = slot.held_until + timedelta(seconds=1)
    assert [s.monitor_id for s in claims.claim_due(later).slots] == [monitor.pk]


@pytest.mark.parametrize("lock", [ROW, TABLE, INCIDENTS])
def test_a_check_stuck_after_its_request_saves_nothing_and_is_soon_made_again(
    committed, after_a_second, fake_check, monkeypatch, settings, lock
):
    """The lock outlasts the check, and what the check does once it failed."""
    settings.PULSE_FAIL_THRESHOLD = 1
    monitor = create_monitor(None, name="daily", interval_s=86_400)
    claims.claim_due()
    fake_check(ok=False)
    answer: Callable[[Monitor], Observation] = fake_check.probe

    with ExitStack() as locks:

        def locked_meanwhile(checked: Monitor) -> Observation:
            locks.enter_context(held_by_another(committed, lock))
            return answer(checked)

        monkeypatch.setattr("monitors.services.probe", locked_meanwhile)
        with pytest.raises(DatabaseError) as raised:
            tasks._check_in_its_slot(monitor.pk, claimed=True)

    assert timed_out(raised.value)
    monitor.refresh_from_db()
    assert not Check.objects.exists(), "a result without its incident decision"
    assert not Incident.objects.exists()
    assert monitor.last_checked_at is None

    monkeypatch.setattr("monitors.services.probe", answer)
    comes_again = [monitor.next_check_at, monitor.check_held_until]
    assert min(filter(None, comes_again)) <= database_clock() + claims.HELD_FOR
    Monitor.objects.update(check_held_until=database_clock())
    assert [s.monitor_id for s in claims.claim_due().slots] == [monitor.pk]
    tasks._check_in_its_slot(monitor.pk, claimed=True)
    assert Check.objects.count() == 1
    assert Incident.objects.get().monitor_id == monitor.pk
    assert Alert.objects.count() == 1


@pytest.mark.parametrize("cut_at", ["probe", "incident_rules.evaluate"])
def test_a_check_that_loses_its_connection_saves_nothing_and_is_soon_made_again(
    committed, fake_check, monkeypatch, settings, cut_at
):
    """Postgres restarts while the check runs, and answers again when it ends."""
    settings.PULSE_FAIL_THRESHOLD = 1
    monitor = create_monitor(None, name="daily", interval_s=86_400)
    claims.claim_due()
    fake_check(ok=False)
    work = f"monitors.services.{cut_at}"
    real: Callable[..., Any] = (
        fake_check.probe if cut_at == "probe" else incident_rules.evaluate
    )

    def cut_off(*args: Any) -> Any:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            (pid,) = cursor.fetchone()
        ended_by_another(pid)
        return real(*args)

    monkeypatch.setattr(work, cut_off)
    with pytest.raises(DatabaseError):
        tasks._check_in_its_slot(monitor.pk, claimed=True)
    monkeypatch.setattr(work, real)
    now = database_clock()

    monitor.refresh_from_db()
    assert not Check.objects.exists()
    assert monitor.last_checked_at is None
    not_yet = claims.claim_due(now)
    assert (not_yet.slots, not_yet.in_use) == ([], 0), "no loop"
    (again,) = claims.claim_due(now + claims.HELD_FOR).slots
    assert again.monitor_id == monitor.pk


def ended_by_another(pid: int) -> None:
    def end() -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])
        finally:
            connection.close()

    other = threading.Thread(target=end)
    other.start()
    other.join()


def test_celery_calls_it_before_it_forks():
    assert celery_app.bound_statements in [
        receiver() if isinstance(receiver, weakref.ref) else receiver
        for _, receiver in worker_init.receivers
    ]
