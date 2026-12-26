"""Incident state machine, tested without Django or a database.

Results are oldest first, most recent last. N = failures in a row to open,
M = successes in a row to resolve.
"""

import pytest

from monitors.incidents import Action, Pattern, Rule, decide, opening, rule_for

OK, FAIL = True, False
N, M = 3, 2


def decide_(results, incident_open=False):
    return decide(results, incident_open, fail_threshold=N, ok_threshold=M)


# --- the five cases from the ticket ---------------------------------------


def test_three_failures_in_a_row_opens():
    assert decide_([FAIL, FAIL, FAIL]) == Action.OPEN


def test_two_failures_then_a_success_does_nothing():
    assert decide_([FAIL, FAIL, OK]) == Action.NOTHING


def test_open_incident_plus_two_successes_resolves():
    assert decide_([OK, OK], incident_open=True) == Action.RESOLVE


def test_open_incident_success_then_failure_stays_open():
    assert decide_([OK, FAIL], incident_open=True) == Action.NOTHING


def test_an_incident_never_opens_twice():
    assert decide_([FAIL, FAIL, FAIL], incident_open=True) == Action.NOTHING


# --- edge cases the rules imply -------------------------------------------


def test_fewer_results_than_threshold_does_nothing():
    assert decide_([FAIL, FAIL]) == Action.NOTHING


def test_a_blip_between_successes_does_nothing():
    assert decide_([OK, FAIL, OK]) == Action.NOTHING


def test_only_the_most_recent_results_count():
    assert decide_([FAIL, FAIL, FAIL, OK]) == Action.NOTHING


def test_no_results_does_nothing():
    assert decide_([]) == Action.NOTHING
    assert decide_([], incident_open=True) == Action.NOTHING


def test_thresholds_below_one_are_rejected():
    with pytest.raises(ValueError):
        decide([FAIL], False, fail_threshold=0, ok_threshold=2)


# --- how an incident opens --------------------------------------------------

RULE = rule_for(60, raw_days=7, fail_threshold=N, ok_threshold=M)


def results(codes: str) -> list[bool]:
    return [code == "P" for code in codes]


def opening_(codes: str, repeat: bool = False, rule: Rule = RULE) -> Pattern | None:
    return opening(results(codes), results(codes), repeat, rule)


def test_failures_in_a_row_are_an_outage():
    assert opening_("PPFFF") is Pattern.OUTAGE


def test_failures_in_a_row_soon_after_the_previous_incident_are_a_repeat():
    assert opening_("PPFFF", repeat=True) is Pattern.REPEAT


def test_nine_failures_scattered_over_the_window_are_intermittent():
    assert opening_("FP" * 8 + "F") is Pattern.INTERMITTENT
    assert opening_("FP" * 7 + "F") is None, "eight are not enough"


def test_an_intermittent_fault_is_never_a_repeat():
    assert opening_("FP" * 8 + "F", repeat=True) is Pattern.INTERMITTENT


def test_nothing_opens_on_a_passing_check():
    assert opening_("FP" * 15) is None


def test_failures_in_a_row_win_over_the_share():
    assert opening_("FP" * 8 + "FFF") is Pattern.OUTAGE


def test_failures_before_the_window_do_not_count():
    window = "F" + "P" * 14 + "FP" * 7 + "F"
    assert len(window) == 30
    assert opening_(window) is Pattern.INTERMITTENT
    assert opening_("FP" + window[1:]) is None


def test_the_share_reads_its_own_results():
    """A gap in checking cuts the share's results, never the run's."""
    scattered = results("FP" * 8 + "F")
    assert opening(scattered, results("F"), False, RULE) is None
    assert opening(results("FFF"), results("F"), False, RULE) is Pattern.OUTAGE


def test_no_results_open_nothing():
    assert opening([], [], False, RULE) is None


# --- the numbers for each interval ------------------------------------------

HOUR = 3600


@pytest.mark.parametrize(
    ("interval_s", "raw_days", "share", "window", "steady_passes"),
    [
        (10, 7, 9, 30, 10),
        (60, 7, 9, 30, 10),
        (5 * HOUR, 7, 9, 30, 10),
        (20_160, 7, 9, 30, 10),
        (6 * HOUR, 7, 9, 28, 10),
        (8 * HOUR, 7, 7, 21, 7),
        (12 * HOUR, 7, 5, 14, 5),
        (16 * HOUR, 7, 3, 10, 4),
        (24 * HOUR, 7, 3, 7, 3),
        (10, 3, 9, 30, 10),
        (5 * HOUR, 3, 5, 14, 5),
        (20_160, 3, 4, 12, 4),
        (6 * HOUR, 3, 4, 12, 4),
        (8 * HOUR, 3, 3, 9, 3),
        (12 * HOUR, 3, 3, 6, 2),
        (16 * HOUR, 3, 3, 4, 2),
        (24 * HOUR, 3, 3, 3, 2),
    ],
)
def test_the_rule_of_an_interval(interval_s, raw_days, share, window, steady_passes):
    assert rule_for(interval_s, raw_days, N, M) == Rule(
        fail_threshold=N,
        window=window,
        share=share,
        ok_threshold=M,
        steady_passes=steady_passes,
    )


def test_thresholds_above_the_defaults_raise_the_share_and_the_passes():
    assert rule_for(60, 10, 10, 10) == Rule(10, 30, 10, 10, 10)
    assert rule_for(24 * HOUR, 10, 10, 10) == Rule(10, 10, 10, 10, 10)


def test_only_an_outage_ends_after_the_short_recovery():
    assert RULE.passes(Pattern.OUTAGE) == 2
    assert RULE.passes(Pattern.REPEAT) == 10
    assert RULE.passes(Pattern.INTERMITTENT) == 10
