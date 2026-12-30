"""The scheduled path: beat -> enqueue_due_checks -> run_check -> services.check_monitor.

A Celery task object called like a function runs its body in-process, so the tasks
are called directly. The tick starts in public, as in the worker, and what it queues
is recorded by `published` instead of sent; the check lock is real, on the test
Redis database (see `redis_db`).
"""

import logging
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.conf import settings
from django.utils import timezone

from config.celery import app
from monitors import claims, tasks
from monitors.models import MAX_TIMEOUT_S, NEVER_DUE, Check, Incident, Monitor
from orgs.tenancy import in_schema
from tests.conftest import Published, create_monitor, schema_of

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("redis_db")]


def make_monitor(
    name: str, *, interval_s: int = 30, next_check_at: datetime | None = None
) -> Monitor:
    """A monitor in acme, wherever the test is."""
    fields: dict[str, Any] = {"name": name, "interval_s": interval_s}
    if next_check_at is not None:
        fields["next_check_at"] = next_check_at
    with in_schema(schema_of("acme")):
        return create_monitor(**fields)


def queued_ids(published: list[Published]) -> list[int]:
    """The monitors acme's run_check messages are for."""
    assert {message.task for message in published} <= {tasks.run_check.name}
    assert {message.schema for message in published} <= {schema_of("acme")}
    return sorted(message.args[0] for message in published)


@pytest.mark.starts_in_public
def test_enqueue_queues_new_and_due_monitors_only(published):
    now = timezone.now()
    new = make_monitor("new")
    make_monitor("later", next_check_at=now + timedelta(seconds=5))
    due = make_monitor("due", next_check_at=now - timedelta(seconds=1))

    assert tasks.enqueue_due_checks() == 2
    assert queued_ids(published) == sorted([new.pk, due.pk])


@pytest.mark.starts_in_public
def test_enqueue_with_nothing_due_queues_nothing(published):
    make_monitor("later", next_check_at=timezone.now() + timedelta(seconds=5))

    assert tasks.enqueue_due_checks() == 0
    assert published == []


@pytest.mark.starts_in_public
def test_a_queued_check_expires_after_ten_minutes_whatever_its_interval(published):
    make_monitor("m", interval_s=45)
    make_monitor("daily", interval_s=86_400)

    tasks.enqueue_due_checks()

    assert [message.options["expires"] for message in published] == [600, 600]


@pytest.mark.starts_in_public
def test_a_monitor_is_queued_once_per_interval_even_if_its_check_never_finishes(
    published,
):
    """The duplicate-check bug: "due" used to last until the check had finished."""
    make_monitor("m")
    assert tasks.enqueue_due_checks() == 1

    assert tasks.enqueue_due_checks() == 0
    assert tasks.enqueue_due_checks() == 0
    assert len(queued_ids(published)) == 1


def test_run_check_records_the_check_and_stamps_the_monitor(monitor, fake_check):
    tasks.run_check(monitor.pk)

    monitor.refresh_from_db()
    check = Check.objects.get(monitor=monitor)
    assert monitor.last_checked_at == check.checked_at


def test_run_check_for_a_deleted_monitor_does_nothing(fake_check):
    tasks.run_check(999_999)  # the row is gone, the message is stale: not an error

    assert not Check.objects.exists()


def soft_delete(monitor: Monitor) -> None:
    """As the deletion leaves it, without its service."""
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7), next_check_at=NEVER_DUE
    )


def test_run_check_of_a_soft_deleted_monitor_logs_and_saves_nothing(
    monitor, fake_check, caplog
):
    soft_delete(monitor)
    caplog.set_level(logging.INFO, logger="monitors.tasks")

    tasks.run_check(monitor.pk)

    assert not Check.objects.exists()
    assert fake_check.calls == []
    assert f"monitor {monitor.pk} was deleted before its check ran" in caplog.text


def test_a_check_in_flight_when_its_monitor_is_deleted_saves_and_opens_nothing(
    monitor, fake_check, caplog, monkeypatch
):
    caplog.set_level(logging.INFO, logger="monitors.tasks")
    fake_check(ok=False)
    for _ in range(settings.PULSE_FAIL_THRESHOLD - 1):
        tasks.run_check(monitor.pk)

    def deleted_while_probing(monitor: Monitor, client: Any = None) -> Any:
        soft_delete(monitor)
        return fake_check.probe(monitor, client)

    monkeypatch.setattr("monitors.services.probe", deleted_while_probing)

    tasks.run_check(monitor.pk)

    assert Check.objects.count() == settings.PULSE_FAIL_THRESHOLD - 1
    assert not Incident.objects.exists()
    assert f"monitor {monitor.pk} was deleted before its check ran" in caplog.text


def test_run_check_skips_a_monitor_another_worker_is_checking(
    monitor, fake_check, redis_db
):
    key = tasks.lock_key(monitor.pk)
    redis_db.set(key, "the other worker's token")

    tasks.run_check(monitor.pk)

    assert fake_check.calls == []
    assert not Check.objects.exists()
    assert redis_db.get(key) == b"the other worker's token"


def test_run_check_frees_the_lock_when_it_finishes(monitor, fake_check, redis_db):
    tasks.run_check(monitor.pk)
    tasks.run_check(monitor.pk)

    assert len(fake_check.calls) == 2
    assert redis_db.keys("lock:*") == []


def test_run_check_frees_the_lock_when_the_check_blows_up(
    monitor, monkeypatch, redis_db
):
    def boom(monitor):
        raise RuntimeError("database gone")

    monkeypatch.setattr("monitors.services.check_monitor", boom)

    with pytest.raises(RuntimeError):
        tasks.run_check(monitor.pk)

    assert redis_db.keys("lock:*") == []


def test_run_check_leaves_a_lock_it_no_longer_owns(
    monitor, monkeypatch, redis_db, caplog
):
    key = tasks.lock_key(monitor.pk)

    def lock_expires_and_is_retaken(monitor_id, slot):
        redis_db.set(key, "the next worker's token")

    monkeypatch.setattr(tasks, "_check", lock_expires_and_is_retaken)

    with caplog.at_level("WARNING"):
        tasks.run_check(monitor.pk)

    assert redis_db.get(key) == b"the next worker's token"
    assert "lock expired before the check finished" in caplog.text


def test_the_lock_outlives_the_longest_a_check_can_run():
    assert tasks.run_check.time_limit == tasks.CHECK_TIME_LIMIT_S
    assert tasks.CHECK_LOCK_TTL_S > tasks.CHECK_TIME_LIMIT_S > 2 * MAX_TIMEOUT_S


def test_a_killed_check_s_slot_and_lock_end_together():
    """A monitor claimed sooner would find its lock still held."""
    assert claims.HELD_FOR == timedelta(seconds=tasks.CHECK_LOCK_TTL_S)


def test_beat_schedule_names_registered_tasks():
    """A typo here would only show up as "Received unregistered task" in the worker log."""
    # As the worker does at start: autodiscovery is lazy, so without this only the
    # task modules this run's other imports loaded are registered.
    app.loader.import_default_modules()
    for entry in settings.CELERY_BEAT_SCHEDULE.values():
        assert entry["task"] in app.tasks


def queue_of(task_name: str) -> str:
    """The queue a message for this task goes to, as beat and every sender route it."""
    queue: str = app.amqp.router.route({}, task_name)["queue"].name
    return queue


def test_the_tick_goes_to_the_scheduler_queue_and_the_checks_to_the_default():
    """A stopped worker and a stopped scheduler must be told apart (docs/adr/0058)."""
    assert queue_of("monitors.tasks.enqueue_due_checks") == "scheduler"
    assert queue_of("monitors.tasks.run_check") == app.conf.task_default_queue
    assert queue_of("monitors.tasks.roll_up_checks") == app.conf.task_default_queue
