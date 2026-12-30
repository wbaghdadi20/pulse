"""Claiming due monitors (docs/adr/0069): never more of an organization's checks at once
than its limit, each claim starting one check at most, and none lost."""

import threading
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from core.db import database_clock
from monitors import claims, shares
from monitors.claims import CLAIM_LOCK_TIMEOUT_MS, HELD_FOR, Slot
from monitors.errors import MonitorNotFound
from monitors.models import NEVER_DUE, Monitor
from orgs.models import Organization
from tests.conftest import create_monitor


def due_monitors(count: int, *, due: datetime | None = None, **fields) -> list[Monitor]:
    """Due one second apart, the first the longest."""
    first = due or database_clock() - timedelta(minutes=1)
    return [
        create_monitor(
            None,
            name=f"due at {first + timedelta(seconds=n)}",
            next_check_at=first + timedelta(seconds=n),
            **fields,
        )
        for n in range(count)
    ]


def claimed(now: datetime | None = None) -> list[int]:
    return [slot.monitor_id for slot in claims.claim_due(now).slots]


def started(slot: Slot, now: datetime | None = None) -> Slot | None:
    return claims.start(slot.monitor_id, claimed=True, now=now)


@pytest.fixture
def two_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shares, "allowed", lambda: 2)


# --- the limit ----------------------------------------------------------------------


@pytest.mark.django_db
def test_an_organization_has_at_most_its_limit_queued_the_longest_due_first(
    two_at_once,
):
    monitors = due_monitors(5)

    assert claimed() == [monitors[0].pk, monitors[1].pk]
    assert claimed() == [], "both slots are held by checks still in the queue"


@pytest.mark.django_db
def test_two_at_once_unless_set():
    due_monitors(7)

    assert len(claimed()) == 2


@pytest.mark.django_db
def test_a_started_check_still_holds_its_slot(two_at_once):
    due_monitors(5)
    for slot in claims.claim_due().slots:
        assert started(slot) is not None

    assert claimed() == []


@pytest.mark.django_db
def test_another_organization_s_slots_are_its_own(two_at_once, globex):
    with globex:
        due_monitors(5)
        assert len(claimed()) == 2
    acme_s = due_monitors(1)

    assert claimed() == [acme_s[0].pk]


@pytest.mark.django_db
def test_a_check_that_ends_passes_its_slot_to_the_monitor_due_longest(two_at_once):
    monitors = due_monitors(5)
    first, _second = claims.claim_due().slots
    running = started(first)
    assert running is not None

    passed_on = claims.claim_due(ended=running)

    assert [slot.monitor_id for slot in passed_on.slots] == [monitors[2].pk]
    assert passed_on.in_use == 2


@pytest.mark.django_db
def test_a_check_that_ends_with_nothing_due_frees_its_slot(two_at_once):
    due_monitors(1)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    assert running is not None

    assert claims.claim_due(ended=running) == claims.Claimed([], in_use=0)


@pytest.mark.django_db
def test_a_monitor_deleted_while_its_check_runs_holds_its_slot_to_the_end(two_at_once):
    monitors = due_monitors(5)
    first, _second = claims.claim_due().slots
    running = started(first)
    assert running is not None
    now = database_clock()
    Monitor.objects.filter(pk=running.monitor_id).update(
        deleted_at=now, purge_after=now + timedelta(days=7)
    )

    assert claimed() == []
    passed_on = claims.claim_due(ended=running).slots
    assert [slot.monitor_id for slot in passed_on] == [monitors[2].pk]


@pytest.mark.django_db
def test_a_check_that_ends_late_frees_only_its_own_claim():
    due_monitors(1)
    (old,) = claims.claim_due().slots
    later = old.held_until + timedelta(seconds=1)
    (current,) = claims.claim_due(later).slots

    claims.free([old])

    held = Monitor.objects.get(pk=current.monitor_id).check_held_until
    assert held == current.held_until


# --- a claim starts one check at most, and none is lost -------------------------------


@pytest.mark.django_db
def test_a_monitor_stays_due_until_its_check_starts():
    (monitor,) = due_monitors(1, interval_s=30)
    due = monitor.next_check_at
    (slot,) = claims.claim_due(due).slots
    monitor.refresh_from_db()
    assert monitor.next_check_at == due

    started(slot, due + timedelta(seconds=4))

    monitor.refresh_from_db()
    assert monitor.next_check_at == due + timedelta(seconds=30)
    assert monitor.check_lateness == timedelta(seconds=4)


@pytest.mark.django_db
def test_a_message_that_is_lost_loses_no_check():
    (monitor,) = due_monitors(1, interval_s=86_400)
    now = database_clock()
    assert claimed(now) == [monitor.pk]

    assert claimed(now + HELD_FOR - timedelta(milliseconds=1)) == []
    assert claimed(now + HELD_FOR) == [monitor.pk]


@pytest.mark.django_db
def test_a_message_whose_slot_ran_out_starts_nothing():
    """Another monitor may hold the slot by now: starting would be one too many."""
    due_monitors(1)
    (slot,) = claims.claim_due().slots

    assert started(slot, slot.held_until) is None


@pytest.mark.django_db
def test_claimed_again_a_monitor_is_started_by_its_first_message_and_only_once():
    """The first message is ahead in the queue: an organization whose checks wait
    longer than a slot is held would otherwise never reach its front."""
    due_monitors(1)
    (first,) = claims.claim_due().slots
    now = first.held_until
    (again,) = claims.claim_due(now).slots

    running = started(first, now)

    assert running is not None
    assert started(again, now) is None, "while the check runs"
    claims.free([running])
    assert started(again, now) is None, "nor after it"


@pytest.mark.django_db
def test_a_killed_check_s_slot_is_free_when_its_lock_is():
    """Its process was killed: nothing freed the slot."""
    (monitor,) = due_monitors(1, interval_s=60)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    assert running is not None

    just_before = running.held_until - timedelta(milliseconds=1)
    assert claims.claim_due(just_before) == claims.Claimed([], in_use=1, active=True)
    assert claimed(running.held_until) == [monitor.pk]


@pytest.mark.django_db
def test_a_killed_check_is_made_again_when_its_slot_ran_out_not_an_interval_later():
    (monitor,) = due_monitors(1, interval_s=86_400)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    assert running is not None

    (again,) = claims.claim_due(running.held_until).slots

    assert again.monitor_id == monitor.pk
    assert started(again, running.held_until) is not None


@pytest.mark.django_db
def test_a_killed_check_takes_its_turn_among_the_monitors_due(monkeypatch):
    monkeypatch.setattr(shares, "allowed", lambda: 5)
    (killed,) = due_monitors(1, interval_s=86_400)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    assert running is not None
    end = running.held_until
    (before,) = due_monitors(1, due=end - timedelta(seconds=5))
    (after,) = due_monitors(1, due=end + timedelta(seconds=5))

    assert claimed(end + timedelta(seconds=9)) == [before.pk, killed.pk, after.pk]


@pytest.mark.django_db
def test_a_deleted_monitor_starts_nothing():
    (monitor,) = due_monitors(1)
    (slot,) = claims.claim_due().slots
    now = database_clock()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7)
    )

    with pytest.raises(MonitorNotFound):
        started(slot)
    assert claims.claim_due().in_use == 0, "its slot is free"


@pytest.mark.django_db
def test_a_deleted_monitor_is_never_claimed_even_when_due():
    now = database_clock()
    due_monitors(1, deleted_at=now, purge_after=now + timedelta(days=7))

    assert claimed() == []


@pytest.mark.django_db
def test_a_check_that_could_not_be_recorded_is_due_again(two_at_once):
    monitors = due_monitors(4, interval_s=86_400)
    first, _second = claims.claim_due().slots
    running = started(first)
    assert running is not None

    passed_on = claims.claim_due(ended=running, again=True)

    assert [s.monitor_id for s in passed_on.slots] == [monitors[2].pk]
    due_at = Monitor.objects.get(pk=first.monitor_id).next_check_at
    assert database_clock() < due_at <= running.held_until + timedelta(seconds=5)


@pytest.mark.django_db
def test_made_again_a_check_never_waits_longer_than_its_interval():
    (monitor,) = due_monitors(1, interval_s=10)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    assert running is not None

    claims.claim_due(ended=running, again=True)

    monitor.refresh_from_db()
    assert monitor.next_check_at <= database_clock() + timedelta(seconds=10)


@pytest.mark.django_db
def test_a_monitor_deleted_during_its_check_is_not_made_due_again():
    """The previous release claims by the due time alone."""
    (monitor,) = due_monitors(1)
    (slot,) = claims.claim_due().slots
    running = started(slot)
    now = database_clock()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7), next_check_at=NEVER_DUE
    )

    claims.claim_due(ended=running, again=True)

    deleted = Monitor.all_objects.get(pk=monitor.pk)
    assert deleted.next_check_at == NEVER_DUE
    assert deleted.check_held_until is None


# --- the grid of due times ------------------------------------------------------------


def check_at(now: datetime) -> list[int]:
    """One tick at `now`, every check it queues starting and ending at once."""
    slots = claims.claim_due(now).slots
    for slot in slots:
        running = started(slot, now)
        assert running is not None
        claims.free([running])
    return [slot.monitor_id for slot in slots]


@pytest.mark.django_db
def test_a_new_monitor_is_due_straight_away(monitor):
    assert claimed() == [monitor.pk]


@pytest.mark.django_db
def test_a_monitor_is_due_again_exactly_when_its_next_slot_arrives():
    (monitor,) = due_monitors(1, interval_s=30)
    slot = monitor.next_check_at
    check_at(slot + timedelta(milliseconds=40))
    following = slot + timedelta(seconds=30)

    assert check_at(following - timedelta(milliseconds=1)) == []
    assert check_at(following) == [monitor.pk]


@pytest.mark.django_db
def test_a_scheduler_that_runs_a_little_late_does_not_skip_the_next_tick():
    """Ticks every 10 s for a 10 s monitor, each a few ms late: due at every one."""
    (monitor,) = due_monitors(1, interval_s=10, timeout_s=5)
    first_tick = monitor.next_check_at
    lateness_ms = [30, 5, 45, 1, 20]

    checked = [
        check_at(first_tick + timedelta(seconds=10 * tick, milliseconds=late))
        for tick, late in enumerate(lateness_ms)
    ]

    assert checked == [[monitor.pk]] * len(lateness_ms)


@pytest.mark.django_db
def test_after_missed_slots_the_schedule_restarts_from_now_without_catching_up():
    (monitor,) = due_monitors(1, interval_s=300)
    back_after_an_hour = monitor.next_check_at + timedelta(hours=1)

    assert check_at(back_after_an_hour) == [monitor.pk]

    assert check_at(back_after_an_hour + timedelta(seconds=10)) == []
    monitor.refresh_from_db()
    assert monitor.next_check_at == back_after_an_hour + timedelta(seconds=300)


# --- two claims at once ---------------------------------------------------------------


def on_another_connection[T](org: Organization, work: Callable[[], T]) -> T | None:
    """What `work` returns in a thread, on its own connection, inside `org`; None when
    it raises or takes longer than 3 s."""
    result: list[T] = []

    def run() -> None:
        try:
            # A new connection starts in public: the thread enters the tenant itself.
            with org:
                result.append(work())
        except Exception as exc:
            errors.append(exc)
        finally:
            connection.close()

    errors: list[Exception] = []
    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=3)
    return result[0] if result else None


def test_what_a_committed_test_writes_another_connection_sees(committed):
    monitor = create_monitor(None, name="visible")

    assert on_another_connection(
        committed, lambda: Monitor.objects.filter(pk=monitor.pk).exists()
    )


def test_a_claim_waits_for_the_one_in_progress_and_never_exceeds_the_limit(
    committed, two_at_once
):
    due_monitors(5)
    second: list[claims.Claimed | None] = []

    def claim_meanwhile() -> None:
        second.append(on_another_connection(committed, claims.claim_due))

    other = threading.Thread(target=claim_meanwhile)
    with transaction.atomic():
        first = claims.claim_due()
        other.start()
        other.join(timeout=CLAIM_LOCK_TIMEOUT_MS / 1000 / 4)
        assert other.is_alive(), "waits for this claim to commit"
    other.join()

    assert len(first.slots) == 2
    assert second == [claims.Claimed([], in_use=2, allowed=2, active=True)]


def test_a_claim_that_waits_too_long_gives_up_and_claims_nothing(committed):
    due_monitors(1)

    with transaction.atomic():
        claims.claim_due()
        assert on_another_connection(committed, claims.claim_due) is None

    assert claims.claim_due().in_use == 1


def test_a_monitor_being_changed_is_left_to_the_next_claim(committed):
    changed, other = due_monitors(2)

    with transaction.atomic():
        Monitor.objects.select_for_update().get(pk=changed.pk)
        assert on_another_connection(committed, claimed) == [other.pk]

    assert claimed() == [changed.pk]


def test_a_check_whose_slot_ends_while_it_waits_for_its_row_does_not_start(
    committed, monkeypatch
):
    monkeypatch.setattr(shares, "allowed", lambda: 1)
    late, other = due_monitors(2, due=database_clock() - 2 * HELD_FOR)
    almost_run_out = database_clock() - HELD_FOR + timedelta(seconds=0.5)
    (slot,) = claims.claim_due(almost_run_out).slots
    assert slot.monitor_id == late.pk
    outcome: list[Slot | None] = []

    def start_meanwhile() -> None:
        outcome.append(on_another_connection(committed, lambda: started(slot)))

    starting = threading.Thread(target=start_meanwhile)
    with transaction.atomic():
        Monitor.objects.select_for_update().get(pk=late.pk)
        starting.start()
        starting.join(timeout=1)
        assert starting.is_alive(), "waits for the row"
        assert on_another_connection(committed, claimed) == [other.pk]
    starting.join()

    assert outcome == [None]
    assert claims.claim_due().in_use == 1


def test_a_check_that_waits_for_its_row_starts_with_what_changed_meanwhile(committed):
    (monitor,) = due_monitors(1, interval_s=3_600)
    (slot,) = claims.claim_due().slots
    outcome: list[Slot | None] = []

    def start_meanwhile() -> None:
        outcome.append(on_another_connection(committed, lambda: started(slot)))

    starting = threading.Thread(target=start_meanwhile)
    with transaction.atomic():
        Monitor.objects.filter(pk=monitor.pk).update(interval_s=60)
        starting.start()
        starting.join(timeout=0.5)
        assert starting.is_alive(), "waits for the row"
    starting.join()

    monitor.refresh_from_db()
    assert outcome[0] is not None
    assert monitor.check_held_until == outcome[0].held_until
    assert monitor.next_check_at <= database_clock() + timedelta(seconds=60)


def test_a_check_that_waits_for_its_row_does_not_start_once_another_message_did(
    committed,
):
    due_monitors(1)
    (slot,) = claims.claim_due().slots
    outcome: list[Slot | None] = []

    def start_meanwhile() -> None:
        outcome.append(on_another_connection(committed, lambda: started(slot)))

    second = threading.Thread(target=start_meanwhile)
    with transaction.atomic():
        first = started(slot)
        second.start()
        second.join(timeout=0.5)
        assert second.is_alive(), "waits for the row"
    second.join()

    assert first is not None
    assert outcome == [None]


# --- what a claim costs ---------------------------------------------------------------


@pytest.mark.django_db
def test_a_claim_costs_the_same_queries_however_many_monitors_are_due(monkeypatch):
    monkeypatch.setattr(shares, "allowed", lambda: 100)

    def cost(count: int) -> int:
        due_monitors(count, method="GET" if count == 1 else "HEAD")
        with CaptureQueriesContext(
            connection,
        ) as queries:
            assert len(claimed()) == count
        return len(queries)

    assert cost(1) == cost(30)
