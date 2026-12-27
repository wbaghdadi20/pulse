"""A worker that stands still during a check (a frozen host, a paused container) must
not save its own pause as the target's failure, and must still save a real one."""

import ctypes
import json
import logging
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core import outbound
from core.db import database_clock
from monitors import checks, services, standstill
from monitors.models import Check, Incident
from tests.conftest import FakeTransport, create_monitor

pytestmark = pytest.mark.django_db

PAUSE_S = 1.2  # longer than the shortest timeout_s, 1


def stand_still(seconds: float) -> None:
    """A C call that keeps the GIL: no thread of this process runs meanwhile."""
    ctypes.PyDLL(None).usleep(round(seconds * 1_000_000))


class Target:
    """Answers each request with the next of `answers`, the last one from then on."""

    def __init__(self, *answers: Callable[[httpx.Request], httpx.Response]) -> None:
        self.answers = answers
        self.asked_at: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked_at.append(database_clock())
        turn = min(len(self.asked_at), len(self.answers)) - 1
        return self.answers[turn](request)

    @property
    def requests(self) -> int:
        return len(self.asked_at)


@pytest.fixture
def target(monkeypatch) -> Callable[..., Target]:
    def answering(*answers: Callable[[httpx.Request], httpx.Response]) -> Target:
        made = Target(*answers)
        client = httpx.Client(transport=FakeTransport(made), trust_env=False)
        monkeypatch.setattr(outbound, "client", lambda: client)
        return made

    return answering


def healthy(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


def broken(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500)


def silent(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


def refusing(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused") from ConnectionRefusedError()


def hanging_up(request: httpx.Request) -> httpx.Response:
    raise httpx.RemoteProtocolError("the server gave up on us", request=request)


def paused(answer: Callable[[httpx.Request], httpx.Response], seconds: float = PAUSE_S):
    """Pulse stands still while this target answers."""

    def handler(request: httpx.Request) -> httpx.Response:
        stand_still(seconds)
        return answer(request)

    return handler


def slow(answer: Callable[[httpx.Request], httpx.Response], seconds: float = PAUSE_S):
    """The target takes this long; Pulse runs meanwhile."""

    def handler(request: httpx.Request) -> httpx.Response:
        time.sleep(seconds)
        return answer(request)

    return handler


def check(**fields: Any) -> Check:
    monitor = create_monitor(**{"timeout_s": 1, "interval_s": 60, **fields})
    services.check_monitor(monitor)
    return Check.objects.get(monitor=monitor)


# --- a pause and a healthy target -------------------------------------------------


def test_a_pause_longer_than_the_timeout_is_not_the_targets_failure(target):
    asked = target(paused(healthy), healthy)

    saved = check()

    assert (saved.outcome, saved.error_type, saved.status_code) == ("up", None, 200)
    assert saved.latency_ms < 1000
    assert asked.requests == 2


def test_a_pause_does_not_make_a_fast_answer_slow(target):
    target(paused(healthy, 0.5), healthy)

    assert check(degraded_latency_ms=300).outcome == "up"


def test_the_check_is_dated_by_the_look_that_counted(target):
    asked = target(paused(healthy), healthy)

    saved = check()

    assert asked.asked_at[0] < saved.checked_at < asked.asked_at[1]


def test_pauses_in_three_checks_in_a_row_open_no_incident(target, settings):
    settings.PULSE_FAIL_THRESHOLD = 3
    monitor = create_monitor(timeout_s=1, interval_s=60)

    for _ in range(3):
        target(paused(healthy), healthy)
        services.check_monitor(monitor)

    assert not Incident.objects.filter(monitor=monitor).exists()


def test_the_operator_reads_that_the_worker_stood_still(target, caplog):
    target(paused(healthy), healthy)

    with caplog.at_level(logging.WARNING, logger="monitors.services"):
        saved = check(url="https://target.example.com/?token=secret")

    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith(f"monitor {saved.monitor_id}: the worker stood still for 1")
    assert line.endswith("during its check (timeout), checking again")
    assert "secret" not in line


def test_the_operator_reads_that_there_was_no_time_to_check_again(target, caplog):
    asked = target(paused(healthy, 0.5), healthy)

    with caplog.at_level(logging.WARNING, logger="monitors.services"):
        saved = check(timeout_s=30, degraded_latency_ms=300)

    (line,) = [r.getMessage() for r in caplog.records]
    assert line.endswith("during its check (degraded), no time to check again")
    assert (saved.outcome, asked.requests) == ("degraded", 1)


# --- a real failure beside a pause ------------------------------------------------


def test_a_silent_target_is_down_whatever_the_worker_did(target):
    asked = target(paused(silent), silent)

    saved = check()

    assert (saved.outcome, saved.error_type) == ("down", "timeout")
    assert asked.requests == 2


def test_an_outage_opens_its_incident_on_time_though_every_check_is_paused(
    target, settings
):
    settings.PULSE_FAIL_THRESHOLD = 3
    monitor = create_monitor(timeout_s=1, interval_s=60)
    target(paused(silent))

    for _ in range(3):
        services.check_monitor(monitor)

    assert Incident.objects.get(monitor=monitor).resolved_at is None


def test_the_second_look_counts_even_if_the_worker_stands_still_again(target):
    """No third look and no unknown: a host that keeps pausing hides no outage."""
    asked = target(paused(healthy))

    assert check().outcome == "down"
    assert asked.requests == 2


@pytest.mark.parametrize("answer", [healthy, silent], ids=["late", "silent"])
def test_a_slow_target_is_looked_at_once(target, answer):
    asked = target(slow(answer))

    assert check().error_type == "timeout"
    assert asked.requests == 1


def test_a_pause_shorter_than_the_targets_own_time_asks_nothing_again(target):
    asked = target(slow(paused(silent, 0.3)))

    assert check().error_type == "timeout"
    assert asked.requests == 1


def test_a_broken_target_is_down_though_its_answer_was_read_too_late(target):
    """Too late, any answer is a timeout first: the second probe says what it is."""
    target(paused(broken), broken)

    saved = check()

    assert (saved.outcome, saved.error_type) == ("down", "wrong_status")


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (broken, "wrong_status"),
        (refusing, "connection_refused"),
        (hanging_up, "error"),
    ],
)
def test_a_failure_that_is_not_about_time_stands(target, answer, error):
    asked = target(paused(answer, 0.5))

    assert check().error_type == error
    assert asked.requests == 1


def test_reading_a_large_answer_is_not_a_standstill(target, monkeypatch):
    """No thread runs while Python parses it."""
    target(lambda request: httpx.Response(200, json={"status": "ok"}))
    parse = json.loads

    def long_parse(body: bytes) -> Any:
        stand_still(0.5)
        return parse(body)

    monkeypatch.setattr("monitors.checks.json.loads", long_parse)

    seen = checks.probe(create_monitor(assertions={"status": "ok"}))

    assert seen.assertions_held
    assert seen.stood_still_ms < 250


# --- the time a check may take ----------------------------------------------------


@pytest.mark.parametrize(("timeout_s", "requests"), [(29, 2), (30, 1)])
def test_a_second_look_must_fit_in_the_time_one_look_may_take(
    target, timeout_s, requests
):
    asked = target(paused(healthy, 0.5), healthy)

    check(timeout_s=timeout_s, degraded_latency_ms=300)

    assert asked.requests == requests


# --- seeing the pause -------------------------------------------------------------

WATCHED = """
import time
from monitors import standstill
with standstill.watched() as seen:
    print("watching", flush=True)
    time.sleep(0.5)
print(seen.longest_s)
"""


def test_a_stopped_process_sees_how_long_it_stood_still():
    with subprocess.Popen(
        [sys.executable, "-c", WATCHED], stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        assert process.stdout.readline() == "watching\n"
        process.send_signal(signal.SIGSTOP)
        time.sleep(1)
        process.send_signal(signal.SIGCONT)
        longest_s = float(process.stdout.read())

    assert 0.9 < longest_s < 2


def test_a_wait_is_not_a_standstill():
    with standstill.watched() as seen:
        time.sleep(1)

    assert seen.longest_s < 0.5


def test_a_pause_that_ends_with_the_block_is_seen():
    with standstill.watched() as seen:
        stand_still(0.3)

    assert seen.longest_s > 0.25


def test_it_is_seen_when_the_block_raises():
    with pytest.raises(ValueError), standstill.watched() as seen:
        stand_still(0.3)
        raise ValueError

    assert seen.longest_s > 0.25
