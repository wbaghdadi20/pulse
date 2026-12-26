"""Property-based tests for the incident state machine (D4 Extra).

test_incidents.py pins a handful of hand-picked sequences. Here Hypothesis
generates thousands of random up/down sequences and thresholds instead, and
checks rules that must hold for every one of them. When a rule breaks,
Hypothesis shrinks the input to the smallest sequence that still breaks it.
How many examples run is set by the profile in tests/conftest.py.
"""

from hypothesis import assume, event, given
from hypothesis import strategies as st

from core.system_checks import MAX_THRESHOLD
from monitors.incidents import Action, Pattern, decide, opening, rule_for
from monitors.models import MAX_INTERVAL_S

OK, FAIL = True, False

# "Strategies" describe the shape of the input; Hypothesis picks the values.
# Thresholds stay small relative to the sequence so OPEN and RESOLVE actually
# happen; --hypothesis-show-statistics shows how often (see event() below).
thresholds = st.integers(min_value=1, max_value=MAX_THRESHOLD)
sequences = st.lists(st.booleans(), max_size=60)


def replay(results, *, fail_threshold, ok_threshold):
    """Feed results one check at a time, the way check_monitor() does in production.

    Yields (history so far, incident_open before the decision, action), then
    applies the action to the state exactly as evaluate_incidents() would.
    """
    incident_open = False
    for i in range(1, len(results) + 1):
        history = results[:i]
        action = decide(
            history,
            incident_open,
            fail_threshold=fail_threshold,
            ok_threshold=ok_threshold,
        )
        event(action.value)  # counted in the statistics: proves each branch ran
        yield history, incident_open, action
        if action is Action.OPEN:
            incident_open = True
        elif action is Action.RESOLVE:
            incident_open = False


@given(results=sequences, n=thresholds, m=thresholds)
def test_never_opens_a_second_incident(results, n, m):
    for _, incident_open, action in replay(results, fail_threshold=n, ok_threshold=m):
        if action is Action.OPEN:
            assert not incident_open, "opened while one was already open"


@given(results=sequences, n=thresholds, m=thresholds)
def test_never_resolves_an_incident_that_is_not_open(results, n, m):
    for _, incident_open, action in replay(results, fail_threshold=n, ok_threshold=m):
        if action is Action.RESOLVE:
            assert incident_open, "resolved with nothing open"


@given(results=sequences, n=thresholds, m=thresholds)
def test_every_action_has_the_streak_behind_it(results, n, m):
    """OPEN only after N failures in a row, RESOLVE only after M successes in a row."""
    for history, _, action in replay(results, fail_threshold=n, ok_threshold=m):
        if action is Action.OPEN:
            assert history[-n:] == [FAIL] * n
        elif action is Action.RESOLVE:
            assert history[-m:] == [OK] * m


@given(results=sequences, n=thresholds, m=thresholds, incident_open=st.booleans())
def test_only_the_last_max_n_m_results_matter(results, n, m, incident_open):
    """evaluate_incidents() loads only the last max(N, M) checks (a LIMIT query).

    This proves that cut is safe: dropping older results never changes the answer.
    """
    window = results[-max(n, m) :]
    assert decide(window, incident_open, fail_threshold=n, ok_threshold=m) == decide(
        results, incident_open, fail_threshold=n, ok_threshold=m
    )


# --- how an incident opens, and the numbers behind it -------------------------------

DAY_S = 86_400
intervals = st.integers(min_value=10, max_value=MAX_INTERVAL_S)
raw_days = st.integers(min_value=1, max_value=365)
long_sequences = st.lists(st.booleans(), max_size=90)


@given(interval_s=intervals, days=raw_days, n=thresholds, m=thresholds)
def test_every_rule_fits_the_checks_kept(interval_s, days, n, m):
    """For every pair of thresholds pulse.E014 accepts, a monitor of any interval can
    open and end each pattern on the raw checks it has."""
    assume(max(n, m) <= days)
    rule = rule_for(interval_s, days, n, m)
    kept = days * DAY_S // interval_s

    assert n <= rule.share <= rule.window <= kept
    assert m <= rule.steady_passes <= kept


@given(
    interval_s=intervals,
    days=st.integers(min_value=7, max_value=365),
    n=st.integers(min_value=1, max_value=7),
    m=st.integers(min_value=1, max_value=7),
)
def test_keeping_more_than_seven_days_changes_no_rule(interval_s, days, n, m):
    assert rule_for(interval_s, days, n, m) == rule_for(interval_s, 7, n, m)


@given(results=long_sequences, interval_s=intervals, n=thresholds, repeat=st.booleans())
def test_a_run_of_failures_opens_exactly_when_decide_says(
    results, interval_s, n, repeat
):
    rule = rule_for(interval_s, 10, n, 2)
    pattern = opening(results, results, repeat, rule)
    event(str(pattern))
    in_a_row = decide(results, False, fail_threshold=n, ok_threshold=2) is Action.OPEN

    assert in_a_row == (pattern in (Pattern.OUTAGE, Pattern.REPEAT))
    if in_a_row:
        assert (pattern is Pattern.REPEAT) == repeat


@given(results=long_sequences, interval_s=intervals, n=thresholds)
def test_an_intermittent_opening_has_a_failed_newest_check_and_its_share(
    results, interval_s, n
):
    rule = rule_for(interval_s, 10, n, 2)
    if opening(results, results, False, rule) is Pattern.INTERMITTENT:
        assert results[-1] is FAIL
        assert results[-rule.window :].count(FAIL) >= rule.share


@given(results=long_sequences, interval_s=intervals, n=thresholds, repeat=st.booleans())
def test_no_result_older_than_the_window_changes_an_opening(
    results, interval_s, n, repeat
):
    rule = rule_for(interval_s, 10, n, 2)
    window = results[-rule.window :]

    assert opening(results, results, repeat, rule) == opening(
        window, window, repeat, rule
    )
