"""What a check leaves in the worker's log: nothing when it is healthy, a line that
names the monitor in every other case (docs/adr/0017, amended 2026-12-27)."""

import re
import time
from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from billiard.einfo import ExceptionInfo
from celery.contrib.testing.mocks import TaskMessage
from celery.exceptions import TimeLimitExceeded
from celery.signals import task_prerun
from celery.worker import strategy
from celery.worker.request import Request
from django.utils import timezone

from config.celery import app
from core.db import database_clock
from monitors import tasks
from monitors.models import CheckOutcome, Monitor
from tests.conftest import as_the_worker, schema_of

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("redis_db")]


def received(task: Any, *args: Any, **headers: Any) -> None:
    """The worker's main process takes a message for this task."""
    consumer = Mock(
        hostname="w@h",
        event_dispatcher=SimpleNamespace(enabled=False, send=None),
        disable_rate_limits=True,
        task_buckets=defaultdict(lambda: None),
    )
    consumer.controller.state.revoked = set()
    message = TaskMessage(task.name, args=args, **headers)
    strategy.default(task, app, consumer)(message, None, Mock(), Mock(), [])


def check(monitor: Monitor) -> None:
    received(tasks.run_check, monitor.pk)
    as_the_worker(tasks.run_check, schema_of("acme"), monitor.pk)


def test_a_healthy_check_writes_nothing(monitor, fake_check, written):
    check(monitor)

    assert len(fake_check.calls) == 1
    assert written.lines() == []


@pytest.mark.parametrize(
    ("answer", "outcome", "error"),
    [
        ({"ok": False}, CheckOutcome.DOWN, "timeout"),
        ({"status_code": 503}, CheckOutcome.DOWN, "wrong_status"),
        ({"error_type": "blocked"}, CheckOutcome.DOWN, "blocked"),
        ({"latency_ms": 900}, CheckOutcome.DEGRADED, "None"),
    ],
)
def test_a_check_that_is_not_up_leaves_one_line_naming_the_monitor(
    monitor, fake_check, written, answer, outcome, error
):
    Monitor.objects.filter(pk=monitor.pk).update(degraded_latency_ms=500)
    fake_check(**answer)

    check(monitor)

    (line,) = written.lines()
    assert line["message"].startswith(
        f"monitor {monitor.pk} outcome={outcome} error={error} in "
    )
    assert line["organization"] == "acme"
    assert line["task_id"]


def test_a_healthy_check_held_up_before_it_began_leaves_its_line(
    monitor, fake_check, written
):
    """The target answered at once: the rest was Pulse's own, a lock or a slow
    database, here while the worker entered the organization."""
    Monitor.objects.filter(pk=monitor.pk).update(timeout_s=1)

    def held_up(task: Any = None, **kwargs: Any) -> None:
        time.sleep(1.1)

    task_prerun.connect(held_up)
    try:
        check(monitor)
    finally:
        task_prerun.disconnect(held_up)

    (message,) = written.messages()
    line = re.fullmatch(
        rf"monitor {monitor.pk} outcome=up error=None in (\d+\.\d) s", message
    )
    assert line is not None, message
    assert float(line[1]) >= 1.1


def due_after(monitor: Monitor, left: timedelta) -> None:
    """The check it starts now is an interval late, less `left`: the next one is due
    in `left`."""
    interval = timedelta(seconds=monitor.interval_s)
    Monitor.objects.filter(pk=monitor.pk).update(
        next_check_at=database_clock() + left - interval
    )


def test_a_healthy_check_done_after_the_next_was_due_leaves_its_line(
    monitor, fake_check, written
):
    """It waited behind others for a whole interval."""
    due_after(monitor, -timedelta(milliseconds=1))

    check(monitor)

    (message,) = written.messages()
    assert message.startswith(f"monitor {monitor.pk} outcome=up error=None in ")
    assert message.endswith(", after its next check was due")


def test_a_healthy_check_done_before_the_next_is_due_writes_nothing(
    monitor, fake_check, written
):
    due_after(monitor, timedelta(seconds=30))

    check(monitor)

    assert written.lines() == []


@pytest.mark.parametrize("level", ["DEBUG"])
def test_at_debug_every_line_of_a_healthy_check_is_back(monitor, fake_check, written):
    check(monitor)

    text = "\n".join(written.messages())
    assert "monitors.tasks.run_check[" in text
    assert " received" in text
    assert " succeeded in " in text
    assert f"monitor {monitor.pk} outcome=up error=None in " in text


def test_a_check_that_raises_leaves_its_traceback_and_its_monitor(
    monitor, monkeypatch, written
):
    def boom(monitor: Monitor) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr("monitors.services.check_monitor", boom)

    check(monitor)

    lines = written.lines()
    assert [line["level"] for line in lines] == ["ERROR", "ERROR"]
    assert (
        lines[0]["message"]
        == f"monitor {monitor.pk}: its check ended without a result: "
        "RuntimeError('database gone')"
    )
    assert "database gone" in lines[1]["exc_info"]


def request_for(monitor: Monitor, **headers: Any) -> Request:
    message = TaskMessage(tasks.run_check.name, args=(monitor.pk,), **headers)
    return Request(message, app=app)


def test_a_check_killed_at_its_time_limit_names_its_monitor_once(monitor, written):
    """Celery's own line has the task's id only, which no other line carries now. Its
    pool reports a kill twice, as here: the result, then the timeout."""
    request = request_for(monitor)
    try:
        raise TimeLimitExceeded(tasks.CHECK_TIME_LIMIT_S)
    except TimeLimitExceeded:
        request.on_failure(ExceptionInfo())
    request.on_timeout(soft=False, timeout=tasks.CHECK_TIME_LIMIT_S)

    named = [m for m in written.messages() if m.startswith(f"monitor {monitor.pk}")]
    assert named == [
        f"monitor {monitor.pk}: its check ended without a result: "
        f"TimeLimitExceeded({tasks.CHECK_TIME_LIMIT_S})"
    ]


def test_a_message_that_waited_too_long_names_its_monitor(monitor, written):
    expired = (timezone.now() - timedelta(seconds=1)).isoformat()

    received(tasks.run_check, monitor.pk, expires=expired)

    assert (
        f"monitor {monitor.pk}: the message for its check waited too long in the "
        "queue and was dropped"
    ) in written.messages()


def test_every_other_task_keeps_celerys_two_lines(written):
    received(tasks.enqueue_due_checks)
    as_the_worker(tasks.enqueue_due_checks, "public")

    name = tasks.enqueue_due_checks.name
    text = "\n".join(written.messages())
    assert f"Task {name}[" in text
    assert " received" in text
    assert " succeeded in " in text
