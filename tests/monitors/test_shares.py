"""How many checks an organization may run at once (docs/adr/0069): a few while others
are active, every process when it is alone. In acme, the big one, and globex."""

import logging
import re
from datetime import timedelta
from typing import Any

import pytest
import redis

from core import pipeline
from core.db import database_clock
from monitors import claims, clients, progress, shares, tasks
from monitors.models import Monitor
from orgs.tenancy import current_schema
from tests.conftest import Published, as_the_worker, create_monitor

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("redis_db", "nothing_said"),
    pytest.mark.starts_in_public,
]


@pytest.fixture
def nothing_said(monkeypatch) -> None:
    monkeypatch.setattr(tasks, "_said_at", {})


@pytest.fixture
def eight_processes(settings) -> None:
    settings.PULSE_WORKER_CONCURRENCY = 8


def monitors(count: int, *, due_in: float, **fields: Any) -> list[Monitor]:
    """In the current organization, due in `due_in` seconds, or since."""
    first = database_clock() + timedelta(seconds=due_in)
    return [
        create_monitor(
            None,
            name=f"{n} due {first}",
            next_check_at=first - timedelta(milliseconds=n),
            **fields,
        )
        for n in range(count)
    ]


def tick() -> None:
    as_the_worker(tasks.enqueue_due_checks, "public")


def held(org) -> int:
    with org:
        return Monitor.all_objects.filter(check_held_until__gt=database_clock()).count()


# --- while others are active ----------------------------------------------------------


@pytest.mark.parametrize(
    ("asked", "processes", "at_once"),
    [
        (2, 1, 1),
        (2, 2, 1),
        (2, 3, 1),
        (2, 4, 2),
        (2, 24, 2),
        (5, 24, 5),
        (5, 8, 4),
        (25, 4, 2),
    ],
)
def test_the_setting_holds_up_to_half_of_the_processes(
    settings, asked, processes, at_once
):
    settings.PULSE_CHECKS_PER_ORGANIZATION = asked
    settings.PULSE_WORKER_CONCURRENCY = processes

    assert shares.cap() == at_once


def test_it_is_two_unless_set(settings):
    assert settings.PULSE_CHECKS_PER_ORGANIZATION == 2


@pytest.mark.parametrize(
    "other",
    [
        {"due_in": -1},
        {"due_in": 85},
        {"due_in": 3000, "check_held_until": "held"},
    ],
    ids=["due", "due before a process lent now is back", "being checked"],
)
def test_beside_an_active_organization_the_cap_holds(
    acme, globex, published, eight_processes, other
):
    if "check_held_until" in other:
        other["check_held_until"] = database_clock() + timedelta(seconds=30)
    with globex:
        monitors(1, **other)
    with acme:
        monitors(20, due_in=-1)

    tick()
    tick()

    assert held(acme) == 2


# --- alone ------------------------------------------------------------------------------


def test_alone_an_organization_gets_every_process(
    acme, globex, published, eight_processes
):
    with globex:
        monitors(3, due_in=3600)
    with acme:
        monitors(20, due_in=-1)

    tick()
    assert held(acme) == 2, "nobody knows yet"
    tick()

    assert held(acme) == 8


def test_alone_a_check_that_ends_takes_what_is_free(
    acme, published, eight_processes, fake_check
):
    with acme:
        monitors(20, due_in=-1)
    tick()
    message = published[0]

    as_the_worker(
        tasks.run_check, message.schema, *message.args, headers=message.headers
    )

    assert held(acme) == 8


def test_an_organization_that_becomes_active_ends_it_before_it_is_due(
    acme, globex, published, eight_processes
):
    """What was lent is not taken back: no more is given until it is under the cap."""
    with acme:
        monitors(30, due_in=-1)
    tick()
    tick()
    with globex:
        monitors(1, due_in=89)

    tick()

    assert held(acme) == 8
    with acme:
        first = Monitor.objects.filter(check_held_until__isnull=False).first()
        assert first is not None and first.check_held_until is not None
        ended = claims.Slot(first.pk, first.check_held_until)
        assert claims.claim_due(ended=ended).slots == []


def test_a_new_organization_does_not_get_what_was_lent_to_another(
    acme, globex, published, eight_processes
):
    with acme:
        monitors(1, due_in=30)
    tick()
    with globex:
        monitors(20, due_in=-1)

    tick()

    assert held(globex) == 2


def test_the_longest_check_ends_before_the_other_organization_is_due():
    """Started on the note's last second, and killed at its time limit."""
    longest_s = tasks.run_check.time_limit
    assert longest_s is not None
    assert shares.LENT_BACK_IN == timedelta(seconds=longest_s + shares.NOTED_FOR_S)


# --- lent, and still waiting for a process ------------------------------------------------


def run(message: Published) -> None:
    as_the_worker(
        tasks.run_check, message.schema, *message.args, headers=message.headers
    )


def due_monitors(org) -> int:
    with org:
        return Monitor.objects.filter(next_check_at__lte=database_clock()).count()


@pytest.fixture
def all_lent_to_acme(acme, published, eight_processes) -> list[Published]:
    """Its 20 due monitors have 8 messages, which wait behind a long job: 2 on its own
    share, then 6 lent."""
    with acme:
        monitors(20, due_in=-1)
    tick()
    tick()
    waiting = list(published)
    assert len(waiting) == 8
    published.clear()
    return waiting


def test_only_the_checks_beyond_its_own_share_are_lent(all_lent_to_acme):
    lent = [tasks.LENT_UNTIL in message.headers for message in all_lent_to_acme]

    assert lent == [False] * 2 + [True] * 6


def test_a_lent_check_that_waited_does_not_start_once_another_is_active(
    acme, globex, all_lent_to_acme, published, fake_check
):
    with globex:
        monitors(1, due_in=5)
    tick()

    run(all_lent_to_acme[-1])

    assert due_monitors(acme) == 20, "not checked, and still due"
    assert held(acme) == 7, "its slot is free at once"
    assert published == []


def test_the_organization_s_own_share_starts_all_the_same(
    acme, globex, all_lent_to_acme, published, fake_check
):
    with globex:
        monitors(1, due_in=5)
    tick()

    run(all_lent_to_acme[0])

    assert due_monitors(acme) == 19


def test_a_lent_check_starts_while_the_organization_is_still_alone(
    acme, all_lent_to_acme, published, fake_check
):
    run(all_lent_to_acme[-1])

    assert due_monitors(acme) == 19


def test_what_was_not_started_is_checked_in_the_organization_s_own_share(
    acme, globex, all_lent_to_acme, published, fake_check
):
    """With no further tick: each check that ends, or does not start, passes on."""
    with globex:
        monitors(1, due_in=5)
    tick()
    waiting = all_lent_to_acme
    ran = 0
    while waiting:
        run(waiting.pop(0))
        waiting += published
        published.clear()
        ran += 1
        assert ran <= 26, "20 checks and the 6 that did not start"

    assert due_monitors(acme) == 0
    assert held(acme) == 0


def test_a_lent_check_whose_monitor_was_deleted_frees_its_slot(
    acme, globex, all_lent_to_acme, published, fake_check
):
    last = all_lent_to_acme[-1]
    with globex:
        monitors(1, due_in=5)
    tick()
    with acme:
        now = database_clock()
        Monitor.objects.filter(pk=last.args[0]).update(
            deleted_at=now, purge_after=now + timedelta(days=7)
        )

    run(last)

    assert held(acme) == 7


# --- in doubt, the cap ------------------------------------------------------------------


def test_the_note_ends_by_itself(acme, published, redis_db):
    with acme:
        monitors(1, due_in=30)

    tick()

    assert redis_db.get(shares.ALONE) == acme.schema_name.encode()
    assert 0 < redis_db.ttl(shares.ALONE) <= shares.NOTED_FOR_S


def test_a_tick_that_took_too_long_leaves_no_note(acme, published, redis_db):
    shares.note(acme.schema_name, [], took_s=0.1)

    shares.note(acme.schema_name, [], took_s=shares.NOTED_FOR_S + 1)

    assert redis_db.get(shares.ALONE) is None


def test_a_tick_that_could_not_see_every_organization_says_nobody_is_alone(
    acme, globex, published, monkeypatch, redis_db
):
    real = claims.claim_due

    def broken_in_globex(*args: Any, **kwargs: Any) -> claims.Claimed:
        if current_schema() == globex.schema_name:
            raise RuntimeError
        return real(*args, **kwargs)

    monkeypatch.setattr(claims, "claim_due", broken_in_globex)
    with acme:
        monitors(1, due_in=30)

    tick()

    assert redis_db.get(shares.ALONE) is None


def refusing(*args: Any, **kwargs: Any) -> Any:
    raise redis.ConnectionError


def test_without_redis_the_cap_holds_and_the_tick_goes_on(
    acme, published, eight_processes, monkeypatch
):
    with acme:
        monitors(20, due_in=-1)
    monkeypatch.setattr(clients, "bounded_redis_client", refusing)

    tick()
    tick()

    assert held(acme) == 2
    assert len(published) == 2


# --- held back: in the log and for the metrics token --------------------------------------


def said(caplog) -> list[logging.LogRecord]:
    return [line for line in caplog.records if "checks held back" in line.message]


def test_an_organization_held_back_is_in_the_log_with_how_much(
    acme, globex, published, caplog
):
    with globex:
        monitors(1, due_in=5)
    with acme:
        monitors(5, due_in=-110)

    tick()
    tick()

    (line,) = said(caplog)
    assert line.levelno == logging.WARNING
    said_s = re.fullmatch(
        r"checks held back: 3 due over 10 s ago wait behind the organization's own 2, "
        r"the first for (\d+) s",
        line.message,
    )
    assert said_s is not None
    assert 110 <= int(said_s[1]) < 170


def test_it_is_said_again_after_five_minutes(
    acme, globex, published, caplog, monkeypatch
):
    with globex:
        monitors(1, due_in=5)
    with acme:
        monitors(5, due_in=-110)
    tick()
    monkeypatch.setattr(tasks, "SAID_EVERY_S", 0)

    tick()

    assert len(said(caplog)) == 2


@pytest.mark.parametrize(("count", "since_s"), [(2, 110), (5, 5)])
def test_nothing_waits_or_not_for_long_and_nothing_is_said(
    acme, published, caplog, count, since_s
):
    with acme:
        monitors(count, due_in=-since_s)

    tick()

    assert said(caplog) == []
    assert shares.held_back() == shares.HeldBack(0, 0, 0)


def test_only_the_checks_that_waited_too_long_are_counted(
    acme, globex, published, caplog
):
    with globex:
        monitors(1, due_in=5)
    with acme:
        monitors(3, due_in=-20)
        monitors(36, due_in=-1)

    tick()

    found = shares.held_back()
    assert found is not None
    assert found.checks == 1
    (line,) = said(caplog)
    assert "held back: 1 due over 10 s ago" in line.message


def test_how_much_is_held_back_in_all_is_kept_for_the_health_answer(
    acme, globex, published
):
    with globex:
        monitors(4, due_in=-40)
    with acme:
        monitors(5, due_in=-110)

    tick()

    found = shares.held_back()
    assert found is not None
    assert (found.organizations, found.checks) == (2, 5)
    assert 110 <= found.longest_wait_s < 170, "the longest, not the sum"


def test_with_no_tick_lately_it_is_not_known():
    assert shares.held_back() is None


def test_the_scheduler_signal_stays_ok_when_the_organization_was_just_left_alone(
    acme, published, eight_processes
):
    """Its share is 8 from now on, its checks of the last minute were 2."""
    with acme:
        monitors(5, due_in=-110)
    tick()

    assert pipeline.scheduler().ok


def ticked_ago(redis_db, seconds: int) -> None:
    redis_db.set(progress.TICKED, int(redis_db.time()[0]) - seconds)


def test_with_the_scheduler_stopped_the_signal_fails_though_the_checks_go_on(
    acme, all_lent_to_acme, published, fake_check, redis_db
):
    """Each check that ends claims the next, so its share stays in use: without this it
    would look like one that waits behind its own checks."""
    with acme:
        monitors(20, due_in=-600)
    redis_db.delete(shares.ALONE, shares.HELD_BACK)
    ticked_ago(redis_db, 61)
    for message in all_lent_to_acme:
        run(message)
    assert held(acme) == 2

    verdict = pipeline.scheduler()

    assert not verdict.ok
    assert verdict.reason is not None
    assert "no tick for" in verdict.reason


def test_with_no_tick_in_a_day_the_signal_fails(acme, globex, published, redis_db):
    with globex:
        monitors(1, due_in=5)
    with acme:
        monitors(5, due_in=-110)
    tick()
    redis_db.delete(progress.TICKED)

    assert not pipeline.scheduler().ok


def test_a_tick_that_is_only_late_does_not_fail_the_signal(
    acme, globex, published, redis_db
):
    with globex:
        monitors(1, due_in=5)
    with acme:
        monitors(5, due_in=-110)
    tick()
    ticked_ago(redis_db, 45)

    assert pipeline.scheduler().ok


def test_a_tick_that_queues_nothing_because_the_queue_is_full_is_a_tick(
    acme, published, monkeypatch
):
    monkeypatch.setattr(tasks, "_queue_length", lambda: tasks.QUEUE_FULL_AT)

    tick()

    assert progress.read().ticked_s is not None


def test_a_tick_that_fails_in_one_organization_is_a_tick(
    acme, globex, published, monkeypatch
):
    def broken(*args: Any, **kwargs: Any) -> claims.Claimed:
        raise RuntimeError

    monkeypatch.setattr(claims, "claim_due", broken)

    tick()

    assert progress.read().ticked_s is not None
