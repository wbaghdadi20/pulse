"""No organization's checks hold up another's (docs/adr/0069), through the tasks: the
tick, the message, the worker, and a release beside the previous one."""

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest
from django.conf import settings
from django.db import DatabaseError, DataError, connection, transaction
from django.utils import timezone
from kombu import Connection

from core import pipeline
from core.db import database_clock
from monitors import claims, locks, progress, services, shares, tasks
from monitors.models import Check, Monitor
from monitors.state import State, state_of
from monitors.verdict import Observation
from orgs.models import Organization
from tests.conftest import Published, as_the_worker, create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("redis_db")]


@pytest.fixture(autouse=True)
def two_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shares, "allowed", lambda: 2)


def due(count: int, *, for_s: int = 0, **fields: Any) -> list[Monitor]:
    """In the current organization, due since `for_s` seconds, the first the longest."""
    since = database_clock() - timedelta(seconds=for_s + count)
    return [
        create_monitor(
            None,
            name=f"monitor {n}",
            next_check_at=since + timedelta(seconds=n),
            **fields,
        )
        for n in range(count)
    ]


def queued(published: list[Published], org: Organization) -> list[int]:
    return [m.args[0] for m in published if m.schema == org.schema_name]


def worker_runs(message: Published) -> None:
    """As the worker receives it: every header merged into the request."""
    as_the_worker(
        tasks.run_check, message.schema, *message.args, headers=message.headers
    )


# --- one organization's checks and another's ------------------------------------------


@pytest.mark.starts_in_public
def test_an_organization_whose_checks_hang_holds_two_and_another_s_is_queued(
    acme, globex, published
):
    with globex:
        hanging = due(5, for_s=60)
    tasks.enqueue_due_checks()
    with acme:
        (shop,) = due(1)

    tasks.enqueue_due_checks()

    assert queued(published, globex) == [hanging[0].pk, hanging[1].pk]
    assert queued(published, acme) == [shop.pk]


@pytest.mark.starts_in_public
def test_a_check_that_ends_queues_its_organization_s_next(
    acme, globex, published, fake_check
):
    with globex:
        monitors = due(4)
    with acme:
        due(2)
    tasks.enqueue_due_checks()
    first = next(m for m in published if m.schema == globex.schema_name)
    published.clear()

    worker_runs(first)

    assert queued(published, globex) == [monitors[2].pk]
    assert queued(published, acme) == [], "acme's own checks bring its next"
    with globex:
        assert Check.objects.get().monitor_id == monitors[0].pk


@pytest.mark.starts_in_public
def test_every_due_monitor_is_checked_once_without_another_tick(
    globex, published, fake_check
):
    with globex:
        monitors = due(9)
    tasks.enqueue_due_checks()

    while published:
        assert len(published) <= 2
        worker_runs(published.pop(0))

    with globex:
        checked = Check.objects.order_by("pk").values_list("monitor_id", flat=True)
        assert list(checked) == [m.pk for m in monitors], "the longest due first"
        assert not Monitor.objects.filter(check_held_until__isnull=False).exists()


@pytest.mark.starts_in_public
def test_a_check_that_fails_passes_its_slot_on(globex, published, monkeypatch):
    def boom(monitor: Monitor) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr("monitors.services.check_monitor", boom)
    with globex:
        monitors = due(3)
    tasks.enqueue_due_checks()
    first = published.pop(0)

    worker_runs(first)

    assert queued(published, globex) == [monitors[1].pk, monitors[2].pk]


@pytest.mark.starts_in_public
def test_a_check_of_a_deleted_monitor_passes_its_slot_on(globex, published, fake_check):
    with globex:
        monitors = due(3)
    tasks.enqueue_due_checks()
    with globex:
        Monitor.objects.filter(pk=monitors[0].pk).update(
            deleted_at=timezone.now(), purge_after=timezone.now() + timedelta(days=7)
        )

    worker_runs(published.pop(0))

    assert fake_check.calls == []
    assert queued(published, globex) == [monitors[1].pk, monitors[2].pk]


@pytest.mark.starts_in_public
def test_a_second_message_for_one_due_time_checks_nothing(
    globex, published, fake_check
):
    with globex:
        due(1)
    tasks.enqueue_due_checks()
    message = published.pop(0)
    worker_runs(message)

    worker_runs(message)

    assert len(fake_check.calls) == 1


def test_a_check_queues_the_next_once_another_process_can_run_it(
    acme, published, fake_check, monkeypatch
):
    """Its own monitor is due again when it ends, and a free process takes the
    message at once."""
    slow, _other = due(2, interval_s=10)
    tasks._enqueue_due_checks()
    first = published.pop(0)
    answer: Callable[[Monitor], Observation] = fake_check.probe

    def outlasts_its_interval(monitor: Monitor) -> Observation:
        Monitor.objects.filter(pk=monitor.pk).update(next_check_at=database_clock())
        create_monitor(None, name="due next", next_check_at=database_clock())
        return answer(monitor)

    monkeypatch.setattr("monitors.services.probe", outlasts_its_interval)
    free_at_the_message: list[bool] = []
    real = tasks.run_check.apply_async

    def taken_at_once(args: tuple[int], **kwargs: Any) -> None:
        key = tasks.lock_key(args[0])
        token = locks.acquire(key, 5)
        free_at_the_message.append(token is not None)
        if token is not None:
            locks.release(key, token)
        real(args=args, **kwargs)

    monkeypatch.setattr(tasks.run_check, "apply_async", taken_at_once)

    worker_runs(first)

    assert slow.pk in queued(published, acme)
    assert free_at_the_message == [True]


def test_a_lock_that_cannot_be_released_still_passes_the_slot_on(
    acme, published, fake_check, monkeypatch
):
    monitors = due(3)
    tasks._enqueue_due_checks()
    first = published.pop(0)
    published.clear()

    def broken(key: str, token: str) -> bool:
        raise ConnectionError("no redis")

    monkeypatch.setattr(locks, "release", broken)

    worker_runs(first)

    assert queued(published, acme) == [monitors[2].pk]


# --- nothing is lost ------------------------------------------------------------------


@pytest.mark.starts_in_public
def test_checks_that_could_not_be_queued_are_due_at_the_next_tick(
    globex, published, monkeypatch
):
    with globex:
        monitors = due(2)
    real = tasks.run_check.apply_async
    sent: list[int] = []

    def broker_fails_at_the_second(*args: Any, **kwargs: Any) -> None:
        if sent:
            raise ConnectionError("no broker")
        sent.append(1)
        real(*args, **kwargs)

    monkeypatch.setattr(tasks.run_check, "apply_async", broker_fails_at_the_second)
    with pytest.raises(RuntimeError, match="enqueue_due_checks failed in globex"):
        tasks.enqueue_due_checks()
    monkeypatch.setattr(tasks.run_check, "apply_async", real)

    tasks.enqueue_due_checks()

    assert queued(published, globex) == [monitors[0].pk, monitors[1].pk]


def test_a_slot_that_cannot_be_passed_on_does_not_fail_the_check(
    acme, published, fake_check, monkeypatch, caplog
):
    due(1)
    tasks._enqueue_due_checks()

    def broken(**kwargs: Any) -> None:
        raise DatabaseError("the claim broke")

    monkeypatch.setattr(claims, "claim_due", broken)

    worker_runs(published.pop(0))

    assert Check.objects.count() == 1
    assert "a check's slot was not passed on" in caplog.text


def test_a_result_that_could_not_be_saved_passes_the_slot_on_and_is_made_again(
    acme, published, fake_check, monkeypatch
):
    stuck_one, _second, waiting = due(3, interval_s=86_400)
    tasks._enqueue_due_checks()

    def stuck(monitor: Monitor) -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '10ms'")
            cursor.execute("SELECT pg_sleep(1)")

    monkeypatch.setattr("monitors.services.check_monitor", stuck)

    first = published.pop(0)
    published.clear()
    worker_runs(first)

    assert queued(published, acme) == [waiting.pk]
    stuck_one.refresh_from_db()
    assert stuck_one.next_check_at <= database_clock() + claims.HELD_FOR


def test_an_error_of_pulse_s_own_waits_for_the_next_interval(
    acme, published, monkeypatch
):
    """It would come back every time."""
    (monitor,) = due(1, interval_s=86_400)
    tasks._enqueue_due_checks()

    def broken(monitor: Monitor) -> None:
        raise DataError("value too long")

    monkeypatch.setattr("monitors.services.check_monitor", broken)

    worker_runs(published.pop(0))

    monitor.refresh_from_db()
    assert monitor.check_held_until is None
    assert monitor.next_check_at > database_clock() + timedelta(hours=23)


# --- the queue has an end --------------------------------------------------------------


@pytest.mark.starts_in_public
def test_with_a_full_queue_the_tick_claims_nothing_in_any_organization(
    acme, globex, published, monkeypatch, caplog
):
    """Nothing takes the messages: more of them would only fill Redis."""
    for org in (acme, globex):
        with org:
            due(1)
    monkeypatch.setattr(tasks, "_queue_length", lambda: tasks.QUEUE_FULL_AT)

    assert tasks.enqueue_due_checks() == 0

    assert published == []
    for org in (acme, globex):
        with org:
            assert claims.claim_due().in_use == 1, "still due, no slot was held"
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "no check queued" in warnings[0].getMessage()
    waiting_s = progress.read().waiting_s
    assert waiting_s is not None, "/ready/pipeline's checking counts from now"
    assert waiting_s < 60


@pytest.mark.starts_in_public
def test_below_that_the_tick_claims_again(acme, published, monkeypatch):
    with acme:
        due(1)
    monkeypatch.setattr(tasks, "_queue_length", lambda: tasks.QUEUE_FULL_AT - 1)

    assert tasks.enqueue_due_checks() == 1


def test_the_queue_s_length_is_read_from_the_broker(redis_db, monkeypatch):
    test_db = Connection(
        urlsplit(settings.CELERY_BROKER_URL)._replace(path="/15").geturl()
    )
    monkeypatch.setattr(tasks.run_check.app, "connection_for_write", lambda: test_db)
    assert tasks._queue_length() == 0
    redis_db.rpush("celery", "one", "two")
    redis_db.rpush("deliveries", "another queue's")

    assert tasks._queue_length() == 2


# --- what the operator and the members see --------------------------------------------


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    pipeline.forget()
    yield
    pipeline.forget()


def test_monitors_waiting_behind_their_own_organization_are_not_the_scheduler_s(
    acme, published, signals
):
    due(5, for_s=300)
    assert pipeline.scheduler().ok is False, "nothing claimed any"

    tasks._enqueue_due_checks()
    progress.ticked()

    assert pipeline.scheduler().ok is True


def test_a_free_slot_unused_for_a_minute_is_the_scheduler_s(acme, published, signals):
    due(5, for_s=300)
    tasks._enqueue_due_checks()
    progress.ticked()
    a_minute_ago = database_clock() - pipeline.SCHEDULER_LATE
    Monitor.objects.filter(check_held_until__isnull=False).update(
        check_held_until=a_minute_ago
    )

    assert pipeline.scheduler().ok is False


def test_a_monitor_held_back_turns_unknown_by_the_usual_rule(acme, published):
    monitors = due(3, for_s=600, interval_s=60)
    Monitor.objects.update(last_checked_at=database_clock() - timedelta(minutes=11))

    tasks._enqueue_due_checks()

    held_back = Monitor.objects.get(pk=monitors[2].pk)
    assert held_back.check_held_until is None
    assert state_of(held_back, [], database_clock()).state == State.UNKNOWN


# --- beside the previous release (docs/adr/0041) ----------------------------------------

PREVIOUS_CLAIM = """
UPDATE monitors
SET next_check_at = CASE
    WHEN next_check_at + interval_s * interval '1 second' > %(now)s
    THEN next_check_at + interval_s * interval '1 second'
    ELSE %(now)s + interval_s * interval '1 second' END
WHERE next_check_at <= %(now)s AND deleted_at IS NULL
RETURNING id
"""


def previous_release_claims(now: datetime) -> list[int]:
    """0.3's claim_due_monitors: it knows no slot."""
    with connection.cursor() as cursor:
        cursor.execute(PREVIOUS_CLAIM, {"now": now})
        return sorted(row[0] for row in cursor.fetchall())


def previous_release_checks(monitor_id: int) -> None:
    """0.3's run_check: the lock, the check, and nothing about slots."""
    token = locks.acquire(tasks.lock_key(monitor_id), 90)
    assert token is not None
    services.check_monitor(Monitor.objects.get(pk=monitor_id))
    locks.release(tasks.lock_key(monitor_id), token)


def test_the_previous_scheduler_s_message_is_checked_once_at_its_time(
    acme, published, fake_check
):
    (monitor,) = due(1, interval_s=60)
    assert previous_release_claims(database_clock()) == [monitor.pk]
    monitor.refresh_from_db()
    following = monitor.next_check_at

    as_the_worker(tasks.run_check, acme.schema_name, monitor.pk)

    monitor.refresh_from_db()
    assert Check.objects.count() == 1
    assert monitor.next_check_at == following
    assert monitor.check_held_until is None
    assert monitor.check_lateness is None, "not known: its due time is gone"
    assert claims.claim_due().slots == []


def test_the_previous_worker_s_check_comes_again_when_its_claim_runs_out(
    acme, published, fake_check
):
    """It neither moves the due time nor frees the slot. Named in the ADR: one more
    check within about 100 seconds of the first, then the monitor's own times."""
    (monitor,) = due(1, interval_s=3_600)
    now = database_clock()
    claims.claim_due(now)

    previous_release_checks(monitor.pk)

    assert claims.claim_due(now + claims.HELD_FOR / 2).slots == []
    (again,) = claims.claim_due(now + claims.HELD_FOR).slots
    running = claims.start(again.monitor_id, claimed=True, now=now + claims.HELD_FOR)
    assert running is not None
    claims.free([running])
    monitor.refresh_from_db()
    assert monitor.next_check_at > now + timedelta(minutes=50)


def test_after_a_rollback_the_previous_release_finds_every_monitor(
    acme, published, fake_check
):
    """Held or not: a check queued before the rollback and not started runs too, so
    each such monitor is checked twice at most, once."""
    monitors = due(3, interval_s=60)
    now = database_clock()
    claims.claim_due(now)

    assert previous_release_claims(now) == sorted(m.pk for m in monitors)
    assert previous_release_claims(now) == []


@pytest.mark.starts_in_public
def test_after_the_next_upgrade_old_holds_have_run_out(globex, published, fake_check):
    with globex:
        (monitor,) = due(1, interval_s=60)
        long_ago = database_clock() - timedelta(days=1)
        Monitor.objects.update(check_held_until=long_ago)

    tasks.enqueue_due_checks()
    worker_runs(published.pop(0))

    with globex:
        assert Check.objects.get().monitor_id == monitor.pk
