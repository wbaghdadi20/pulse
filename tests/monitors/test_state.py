"""One rule says what state a monitor is in, and how long a result stays fresh."""

from datetime import UTC, datetime, timedelta

import pytest

from monitors import state
from monitors.models import Incident, Monitor
from monitors.state import State, Status

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
AVAILABILITY = Incident.Kind.AVAILABILITY
LATENCY = Incident.Kind.LATENCY


def monitor(
    interval_s: int = 30,
    checked: timedelta | None = None,
    maintenance_until: datetime | None = None,
) -> Monitor:
    return Monitor(
        interval_s=interval_s,
        last_checked_at=None if checked is None else NOW - checked,
        maintenance_until=maintenance_until,
    )


@pytest.mark.parametrize(
    ("interval_s", "limit_s"),
    [
        (10, 180),
        (30, 180),
        (60, 180),
        (61, 183),
        (3_600, 10_800),
        (86_400, 259_200),
    ],
)
def test_a_result_stays_fresh_three_intervals_and_never_less_than_three_minutes(
    interval_s, limit_s
):
    assert state.freshness_limit(monitor(interval_s)) == timedelta(seconds=limit_s)


@pytest.mark.parametrize(
    ("age_s", "expected"),
    [(179, State.UP), (180, State.UP), (181, State.UNKNOWN)],
)
def test_a_monitor_turns_unknown_just_past_its_freshness_limit(age_s, expected):
    checked = monitor(checked=timedelta(seconds=age_s))

    assert state.state_of(checked, (), NOW).state == expected


def test_one_microsecond_past_the_limit_is_not_fresh():
    checked = monitor(checked=timedelta(seconds=180, microseconds=1))

    assert not state.is_fresh(checked, NOW)


def test_a_monitor_never_checked_is_unknown_with_no_last_result():
    assert state.state_of(monitor(), (), NOW) == Status(State.UNKNOWN, False, None)


def test_an_unknown_monitor_says_when_its_last_result_was():
    unchecked = monitor(checked=timedelta(minutes=4))

    assert state.state_of(unchecked, (), NOW) == Status(
        State.UNKNOWN, False, NOW - timedelta(minutes=4)
    )


def test_an_up_monitor_carries_no_last_result_time():
    assert state.state_of(monitor(checked=timedelta(seconds=10)), (), NOW) == Status(
        State.UP, False, None
    )


def test_a_window_wins_over_not_knowing():
    in_a_window = monitor(
        checked=timedelta(hours=1), maintenance_until=NOW + timedelta(minutes=5)
    )

    assert state.state_of(in_a_window, (), NOW) == Status(
        State.MAINTENANCE, False, None
    )


def test_a_window_that_has_ended_does_not():
    ended = monitor(checked=timedelta(hours=1), maintenance_until=NOW)

    assert state.state_of(ended, (), NOW).state == State.UNKNOWN


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ({AVAILABILITY}, State.DOWN),
        ({LATENCY}, State.DEGRADED),
        ({AVAILABILITY, LATENCY}, State.DOWN),
    ],
)
def test_an_open_incident_no_longer_checked_is_stale(kinds, expected):
    unchecked = monitor(checked=timedelta(minutes=4))

    assert state.state_of(unchecked, kinds, NOW) == Status(
        expected, True, NOW - timedelta(minutes=4)
    )


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [({AVAILABILITY}, State.DOWN), ({LATENCY}, State.DEGRADED)],
)
def test_an_open_incident_still_checked_is_not_stale(kinds, expected):
    checked = monitor(checked=timedelta(seconds=10))

    assert state.state_of(checked, kinds, NOW) == Status(expected, False, None)


def test_an_incident_opened_by_hand_on_a_monitor_never_checked_is_stale():
    assert state.state_of(monitor(), {AVAILABILITY}, NOW) == Status(
        State.DOWN, True, None
    )


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [({AVAILABILITY}, State.DOWN), ({LATENCY}, State.DEGRADED)],
)
def test_an_open_incident_wins_over_a_window(kinds, expected):
    in_a_window = monitor(
        checked=timedelta(seconds=10), maintenance_until=NOW + timedelta(hours=1)
    )

    assert state.state_of(in_a_window, kinds, NOW).state == expected
