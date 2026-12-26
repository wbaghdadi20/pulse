"""A target judged against an availability ratio, and its error budget
(docs/adr/0060): no database. The report around it: test_reliability.py."""

from decimal import Decimal
from fractions import Fraction

import pytest

from monitors.targets import (
    ESTIMATED_TIME,
    INSUFFICIENT_COVERAGE,
    judge_monitor,
    judge_team,
)
from monitors.uptime import Time

TARGET = Decimal("99.900")
MINUTE_MS = 60_000


def down(share: str) -> Fraction:
    """The availability ratio with this percent of the observed time down."""
    return 1 - Fraction(share) / 100


def month(share: str, observed_minutes: int = 43_200) -> Time:
    """30 days, this percent of the time observed in them down."""
    judged = observed_minutes * MINUTE_MS
    return Time(
        eligible_ms=43_200 * MINUTE_MS,
        judged_ms=judged,
        down_ms=int(judged * Fraction(share) / 100),
    )


def test_half_the_budget_used_is_met_with_half_left():
    assert judge_team(down("0.05"), TARGET, low=False, estimated=False) == {
        "availability_target": "99.900",
        "met": True,
        "reason": None,
        "budget_used_percent": 50.0,
        "budget_percent_left": 50.0,
    }


def test_twice_the_budget_used_is_missed_with_minus_100_left():
    judged = judge_team(down("0.2"), TARGET, low=False, estimated=False)

    assert (judged["met"], judged["reason"]) == (False, None)
    assert (judged["budget_used_percent"], judged["budget_percent_left"]) == (
        200.0,
        -100.0,
    )


def test_exactly_at_the_target_is_met_with_nothing_left():
    judged = judge_team(Fraction(999, 1000), TARGET, low=False, estimated=False)

    assert judged["met"] is True
    assert (judged["budget_used_percent"], judged["budget_percent_left"]) == (
        100.0,
        0.0,
    )


def test_just_below_the_target_is_missed():
    judged = judge_team(
        Fraction(998_999, 1_000_000), TARGET, low=False, estimated=False
    )

    assert judged["met"] is False


@pytest.mark.parametrize(
    ("ratio", "met", "used", "left"),
    [
        (Fraction(1), True, 0.0, 100.0),
        (Fraction(9999, 10000), False, 1000.0, -900.0),
    ],
)
def test_the_highest_target(ratio, met, used, left):
    judged = judge_team(ratio, Decimal("99.999"), low=False, estimated=False)

    assert (judged["met"], judged["budget_used_percent"]) == (met, used)
    assert judged["budget_percent_left"] == left


def test_below_the_coverage_line_there_is_no_verdict_but_the_budget_is_shown():
    judged = judge_monitor(month("0.05"), TARGET, low=True, estimated=False)

    assert (judged["met"], judged["reason"]) == (None, INSUFFICIENT_COVERAGE)
    assert (judged["budget_used_percent"], judged["budget_percent_left"]) == (
        50.0,
        50.0,
    )
    assert (judged["budget_minutes"], judged["down_minutes"]) == (43.2, 21.6)


def test_a_missed_target_below_the_line_is_no_verdict_either():
    judged = judge_team(down("5"), TARGET, low=True, estimated=False)

    assert (judged["met"], judged["reason"]) == (None, INSUFFICIENT_COVERAGE)


def test_with_no_observed_time_there_is_no_verdict_and_no_budget():
    judged = judge_monitor(
        Time(eligible_ms=600 * MINUTE_MS), TARGET, low=True, estimated=False
    )

    assert judged == {
        "availability_target": "99.900",
        "met": None,
        "reason": INSUFFICIENT_COVERAGE,
        "budget_used_percent": None,
        "budget_percent_left": None,
        "budget_minutes": None,
        "down_minutes": None,
        "unobserved_minutes": 600,
    }


def test_a_monitors_minutes_come_from_its_observed_time():
    judged = judge_monitor(month("0.05"), TARGET, low=False, estimated=False)

    assert judged == {
        "availability_target": "99.900",
        "met": True,
        "reason": None,
        "budget_used_percent": 50.0,
        "budget_percent_left": 50.0,
        "budget_minutes": 43.2,
        "down_minutes": 21.6,
        "unobserved_minutes": 0,
    }


def test_unobserved_minutes_are_outside_the_budget():
    judged = judge_monitor(month("0.05", 36_720), TARGET, low=True, estimated=False)

    assert judged["unobserved_minutes"] == 6480
    assert (judged["budget_minutes"], judged["down_minutes"]) == (36.72, 18.36)


def test_used_is_rounded_up_and_left_down_and_they_add_up_to_100():
    # A third of the budget: 1 down of 3,000 checks against 99.9.
    judged = judge_team(Fraction(2999, 3000), TARGET, low=False, estimated=False)

    assert (judged["budget_used_percent"], judged["budget_percent_left"]) == (
        33.34,
        66.66,
    )


def test_budget_minutes_are_rounded_down_and_down_minutes_up():
    # 420 observed minutes: a 99.99 target allows 0.042 of them; 2,800 ms is 0.0466...
    time = Time(
        eligible_ms=420 * MINUTE_MS + 1, judged_ms=420 * MINUTE_MS, down_ms=2800
    )
    judged = judge_monitor(time, Decimal("99.99"), low=False, estimated=False)

    assert (judged["budget_minutes"], judged["down_minutes"]) == (0.04, 0.05)
    assert judged["unobserved_minutes"] == 0.01, "a millisecond shows"


@pytest.mark.parametrize(
    ("low", "reason"), [(False, ESTIMATED_TIME), (True, INSUFFICIENT_COVERAGE)]
)
def test_estimated_time_gives_no_verdict_and_too_little_of_it_is_said_first(
    low, reason
):
    judged = judge_monitor(month("0.05"), TARGET, low=low, estimated=True)

    assert (judged["met"], judged["reason"]) == (None, reason)
    assert judged["budget_used_percent"] == 50.0
