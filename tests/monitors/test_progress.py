"""The worker's record of finished checks, which /ready/pipeline's `checking`
reads (docs/adr/0058). Against a real Redis: the scripts read its clock."""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
import redis
from celery.contrib.testing.mocks import TaskMessage
from celery.signals import task_failure, task_postrun, task_prerun
from celery.worker.request import Request

from config.celery import app
from core import pipeline
from monitors import clients, progress, tasks
from monitors.progress import Progress
from tests.conftest import create_monitor


@pytest.fixture(autouse=True)
def forgotten() -> Iterator[None]:
    pipeline.forget()
    yield
    pipeline.forget()


NOW = 1_800_000_000
REDIS_CLOCK = "redis.call('TIME')[1]"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Pins the scripts' clock at NOW; call it to move it. The real one can pass to the
    next second between a write and a read."""
    scripts = {name: getattr(progress, name) for name in ("QUEUED", "DONE", "READ")}

    def at(moment: int) -> None:
        for name, script in scripts.items():
            assert REDIS_CLOCK in script
            monkeypatch.setattr(
                progress, name, script.replace(REDIS_CLOCK, f"'{moment}'")
            )

    at(NOW)
    return at


def queued_ago(redis_db: Any, seconds: int) -> None:
    now = int(redis_db.time()[0])
    redis_db.set(progress.WAITING, now - seconds)


def test_nothing_recorded_is_nothing_waiting(redis_db):
    assert progress.read() == Progress(waiting_s=None, finished_s=None)


def test_a_queue_waits_until_a_check_finishes(redis_db, clock):
    progress.queued()

    assert progress.read() == Progress(waiting_s=0, finished_s=None)

    clock(NOW + 7)
    progress.finished()

    assert progress.read() == Progress(waiting_s=None, finished_s=0)
    clock(NOW + 10)
    assert progress.read() == Progress(waiting_s=None, finished_s=3)


def test_the_times_recorded_are_of_rediss_own_clock(redis_db):
    before = redis_db.time()[0]
    progress.finished()
    progress.queued()
    after = redis_db.time()[0]

    for key in (progress.FINISHED, progress.WAITING):
        assert before <= int(redis_db.get(key)) <= after


def test_a_later_queue_keeps_the_first_ones_time(redis_db, clock):
    progress.queued()
    redis_db.expire(progress.WAITING, 100)
    clock(NOW + 90)

    progress.queued()

    assert progress.read().waiting_s == 90
    assert 100 < redis_db.ttl(progress.WAITING) <= progress.KEPT_S


def test_both_keys_belong_to_the_installation_and_expire(redis_db):
    progress.queued()
    progress.queued()
    progress.finished()
    progress.queued()

    assert sorted(redis_db.keys()) == [
        progress.FINISHED.encode(),
        progress.WAITING.encode(),
    ]
    assert all(0 < redis_db.ttl(key) <= progress.KEPT_S for key in redis_db.keys())


@pytest.mark.django_db
def test_the_tick_records_that_it_queued_checks(redis_db, clock, monkeypatch):
    monkeypatch.setattr(tasks.run_check, "apply_async", lambda *a, **k: None)
    create_monitor(None, name="due now")

    assert tasks._enqueue_due_checks() == 1
    assert progress.read().waiting_s == 0


@pytest.mark.django_db
def test_a_check_that_ends_before_the_tick_returns_leaves_nothing_waiting(
    redis_db, monkeypatch
):
    """A worker as fast as the publish: the tick's record must come first."""
    monkeypatch.setattr(
        tasks.run_check, "apply_async", lambda *a, **k: progress.finished()
    )
    create_monitor(None, name="due now")

    tasks._enqueue_due_checks()

    assert progress.read().waiting_s is None


@pytest.mark.django_db
def test_a_redis_that_fails_the_record_never_stops_the_checks(monkeypatch, caplog):
    sent: list[Any] = []
    monkeypatch.setattr(tasks.run_check, "apply_async", lambda *a, **k: sent.append(a))

    def down() -> None:
        raise redis.ConnectionError("no route")

    monkeypatch.setattr(progress, "queued", down)
    create_monitor(None, name="due now")

    assert tasks._enqueue_due_checks() == 1
    assert len(sent) == 1
    assert "could not record queued checks" in caplog.text


def test_the_record_is_written_with_the_dependency_timeout_too(redis_db, monkeypatch):
    used: list[str] = []
    monkeypatch.setattr(clients, "redis_client", lambda: used.append("unbounded"))

    class Bounded:
        def eval(self, *args: Any) -> None:
            used.append("bounded")

    monkeypatch.setattr(clients, "bounded_redis_client", lambda: Bounded())

    progress.queued()
    progress.finished()

    assert used == ["bounded", "bounded"]


@pytest.mark.django_db
def test_a_tick_with_nothing_due_records_nothing(redis_db):
    assert tasks._enqueue_due_checks() == 0
    assert progress.read().waiting_s is None


def ran(task: Any) -> None:
    """Both signals, as a worker sends them: tenant-schemas-celery's postrun goes
    back to the schema its prerun found, or to one a previous test left behind."""
    task_prerun.send(sender=task, task_id="1", task=task, args=(), kwargs={})
    task_postrun.send(sender=task, task_id="1", task=task)


def test_a_check_ending_either_way_is_recorded(redis_db, clock):
    ran(tasks.run_check)
    assert progress.read().finished_s == 0

    redis_db.flushdb()
    task_failure.send(sender=tasks.run_check, task_id="1", exception=ValueError())
    assert progress.read().finished_s == 0


def test_another_task_ending_is_not_a_check(redis_db):
    ran(tasks.roll_up_checks)

    assert progress.read().finished_s is None


def killed_at_its_time_limit() -> None:
    """What the worker's main process does when it kills a check at its hard limit."""
    request = Request(TaskMessage(tasks.run_check.name, args=(1,)), app=app)
    request.on_timeout(soft=False, timeout=tasks.CHECK_TIME_LIMIT_S)


@pytest.mark.django_db
def test_checks_all_killed_at_their_time_limit_leave_pulse_ok(
    redis_db, anon, monkeypatch
):
    """A tenant's targets that answer too slowly do not stop the worker: each kill
    is a check that ended (SECURITY.md 1)."""
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    create_monitor(None, name="slow target")
    queued_ago(redis_db, 200)

    killed_at_its_time_limit()

    assert progress.read().waiting_s is None
    assert anon.get("/ready/pipeline").status_code == 200


@pytest.mark.django_db
def test_a_stopped_worker_fails_checking(redis_db, anon, monkeypatch):
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    queued_ago(redis_db, 200)

    assert anon.get("/ready/pipeline").status_code == 503


def test_a_kill_is_told_by_task_failure_alone(redis_db, clock):
    """Celery's own path: no task_postrun is sent for a kill, so the record rests
    on task_failure."""
    seen: list[str] = []

    def note(sender: Any = None, **kwargs: Any) -> None:
        seen.append(sender.name)

    task_postrun.connect(note, weak=False)
    try:
        killed_at_its_time_limit()
    finally:
        task_postrun.disconnect(note)

    assert seen == []
    assert progress.read().finished_s == 0


def test_the_api_reads_with_the_dependency_timeout(settings):
    clients.bounded_redis_client.cache_clear()
    settings.PULSE_DEPENDENCY_TIMEOUT_S = 3
    try:
        options = clients.bounded_redis_client().connection_pool.connection_kwargs
    finally:
        clients.bounded_redis_client.cache_clear()

    assert (options["socket_connect_timeout"], options["socket_timeout"]) == (3, 3)
