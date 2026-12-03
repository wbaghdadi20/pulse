"""verdict.judge() and verdict.during_maintenance() as tables: no network, no database."""

from datetime import UTC, datetime, timedelta

import pytest

from monitors.models import CheckOutcome, Incident, Monitor
from monitors.verdict import Observation, Verdict, during_maintenance, judge, passed

UP = Verdict(CheckOutcome.UP, None)
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
DEEP = {"database": "ok"}


def make_monitor(**overrides) -> Monitor:
    fields = {
        "name": "t",
        "url": "http://target:8000/",
        "expected_status": 200,
        "timeout_s": 5,
        "interval_s": 10,
    }
    return Monitor(**{**fields, **overrides})


def down(error_type: str) -> Verdict:
    return Verdict(CheckOutcome.DOWN, error_type)


def answer(status_code: int, latency_ms: int = 80, **fields) -> Observation:
    return Observation(status_code=status_code, latency_ms=latency_ms, **fields)


# --- the expected status: today the one code, exactly -------------------------------


@pytest.mark.parametrize(
    ("expected", "status_code", "verdict"),
    [
        (200, 200, UP),
        (200, 204, down("wrong_status")),
        (200, 301, down("wrong_status")),
        (200, 503, down("wrong_status")),
        (204, 204, UP),
        (204, 200, down("wrong_status")),
        (301, 301, UP),
        (503, 503, UP),
        (599, 599, UP),
    ],
)
def test_the_code_passes_only_when_it_is_the_expected_one(
    expected, status_code, verdict
):
    assert judge(answer(status_code), make_monitor(expected_status=expected)) == verdict


# --- assertions --------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [200, 500, 404])
def test_with_assertions_that_hold_the_status_code_is_ignored(status_code):
    monitor = make_monitor(assertions=DEEP)

    assert judge(answer(status_code, assertions_held=True), monitor) == UP


def test_assertions_that_do_not_hold_are_down():
    monitor = make_monitor(assertions=DEEP)

    assert judge(answer(200, assertions_held=False), monitor) == down(
        "assertion_failed"
    )


# --- codes from 600 to 999 -----------------------------------------------------------


@pytest.mark.parametrize("status_code", [600, 750, 999])
def test_a_code_from_600_to_999_is_down_whatever_is_expected(status_code):
    assert judge(answer(status_code), make_monitor()) == down("wrong_status")


@pytest.mark.parametrize("status_code", [600, 999])
def test_a_code_from_600_to_999_is_down_even_when_the_assertions_hold(status_code):
    monitor = make_monitor(assertions=DEEP)

    assert judge(answer(status_code, assertions_held=True), monitor) == down(
        "wrong_status"
    )


# --- an answer after timeout_s ------------------------------------------------------


def test_an_answer_after_timeout_s_is_a_timeout():
    verdict = judge(answer(200, latency_ms=5001), make_monitor(timeout_s=5))

    assert verdict == down("timeout")


def test_an_answer_at_exactly_timeout_s_is_judged_as_any_other():
    assert judge(answer(200, latency_ms=5000), make_monitor(timeout_s=5)) == UP


@pytest.mark.parametrize(
    "observation",
    [
        answer(999, latency_ms=6000),
        answer(503, latency_ms=6000),
        answer(200, latency_ms=6000, assertions_held=True),
    ],
)
def test_lateness_is_judged_before_the_code_and_the_assertions(observation):
    assert judge(observation, make_monitor(assertions=DEEP)) == down("timeout")


# --- no answer read ----------------------------------------------------------------


@pytest.mark.parametrize(
    "error", ["timeout", "dns", "connection_refused", "blocked", "error"]
)
def test_no_answer_is_down_with_its_cause(error):
    observation = Observation(status_code=None, latency_ms=12, transport_error=error)

    assert judge(observation, make_monitor()) == down(error)


def test_blocked_is_down_even_for_a_monitor_with_assertions():
    observation = Observation(status_code=None, latency_ms=1, transport_error="blocked")

    assert judge(observation, make_monitor(assertions=DEEP)) == down("blocked")


# --- what passes -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "passes"),
    [
        (CheckOutcome.UP, True),
        (CheckOutcome.DEGRADED, True),
        (CheckOutcome.DOWN, False),
    ],
)
def test_up_and_degraded_pass_down_does_not(outcome, passes):
    assert passed(outcome) is passes


# --- maintenance -------------------------------------------------------------------


def in_window(
    started: datetime | None = NOON, ends: datetime = NOON + timedelta(hours=1)
):
    return make_monitor(maintenance_started_at=started, maintenance_until=ends)


def incident(opened_at: datetime) -> Incident:
    return Incident(kind=Incident.Kind.AVAILABILITY, opened_at=opened_at)


def test_a_check_outside_any_window_is_not_marked():
    assert not during_maintenance(make_monitor(), NOON, None)


def test_a_check_in_a_window_is_marked():
    assert during_maintenance(in_window(), NOON + timedelta(minutes=5), None)


def test_a_check_after_the_window_ended_is_not_marked():
    monitor = in_window(ends=NOON + timedelta(minutes=30))

    assert not during_maintenance(monitor, NOON + timedelta(minutes=30), None)
    assert not during_maintenance(monitor, NOON + timedelta(minutes=31), None)


def test_a_check_during_an_outage_that_began_before_the_window_is_not_marked():
    outage = incident(opened_at=NOON - timedelta(minutes=2))

    assert not during_maintenance(in_window(), NOON + timedelta(minutes=5), outage)


def test_a_check_during_an_incident_opened_in_the_window_is_marked():
    planned = incident(opened_at=NOON + timedelta(minutes=1))

    assert during_maintenance(in_window(), NOON + timedelta(minutes=5), planned)


def test_an_incident_opened_as_the_window_starts_is_the_windows():
    planned = incident(opened_at=NOON)

    assert during_maintenance(in_window(), NOON + timedelta(minutes=5), planned)


def test_a_window_with_no_known_start_marks_its_checks():
    outage = incident(opened_at=NOON - timedelta(minutes=2))

    assert during_maintenance(
        in_window(started=None), NOON + timedelta(minutes=5), outage
    )
