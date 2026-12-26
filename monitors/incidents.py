"""The incident state machine: decides when a monitor is really down, and what will
end its incident (docs/adr/0004).

Pure logic: no Django, no database. Callers load the recent check results and
apply the returned action (see incident_rules.py). Keeping it pure makes it trivial
to test and lets D5's mutation testing run against it in isolation.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

DAY_S = 86_400
# The rule of a monitor with at least this many checks in WINDOW_DAYS: SHARE of the
# last WINDOW checks failed opens, STEADY_PASSES in a row end. Fewer checks keep the
# proportions.
WINDOW = 30
SHARE = 9
STEADY_PASSES = 10
WINDOW_DAYS = 7


class Action(Enum):
    OPEN = "open"
    RESOLVE = "resolve"
    NOTHING = "nothing"


class Pattern(Enum):
    """How an incident opened."""

    OUTAGE = "outage"  # failures in a row
    REPEAT = "repeat"  # the same, soon after the previous incident ended
    INTERMITTENT = "intermittent"  # failures scattered among passes


@dataclass(frozen=True)
class Rule:
    """One monitor's numbers, all counted in checks."""

    fail_threshold: int  # failures in a row that open
    window: int  # the newest checks the share is taken of
    share: int  # failures among them that open
    ok_threshold: int  # passes in a row that end an outage
    steady_passes: int  # passes in a row that end any other pattern

    def passes(self, pattern: Pattern) -> int:
        return self.ok_threshold if pattern is Pattern.OUTAGE else self.steady_passes


def rule_for(
    interval_s: int, raw_days: int, fail_threshold: int, ok_threshold: int
) -> Rule:
    in_window_days = min(raw_days, WINDOW_DAYS) * DAY_S // interval_s
    window = max(fail_threshold, min(WINDOW, in_window_days))
    return Rule(
        fail_threshold=fail_threshold,
        window=window,
        share=max(fail_threshold, _rounded_up(window * SHARE, WINDOW)),
        ok_threshold=ok_threshold,
        steady_passes=max(ok_threshold, _rounded_up(window * STEADY_PASSES, WINDOW)),
    )


def _rounded_up(dividend: int, divisor: int) -> int:
    return -(-dividend // divisor)


def opening(
    run: Sequence[bool], recent: Sequence[bool], repeat: bool, rule: Rule
) -> Pattern | None:
    """How these results (oldest first) open an incident, None if they don't.

    `run`: where failures in a row are looked for. `recent`: what the share is taken
    of. `repeat`: the previous incident ended within the window.
    """
    if _last_n_all(run, rule.fail_threshold, value=False):
        return Pattern.REPEAT if repeat else Pattern.OUTAGE
    counted = recent[-rule.window :]
    if counted and not counted[-1] and counted.count(False) >= rule.share:
        return Pattern.INTERMITTENT
    return None


def decide(
    results: Sequence[bool],
    incident_open: bool,
    *,
    fail_threshold: int,
    ok_threshold: int,
) -> Action:
    """Return what should happen given the recent results (oldest first).

    - No open incident: open one after `fail_threshold` failures in a row.
    - Open incident: resolve it after `ok_threshold` successes in a row.
    - Anything else (a blip, not enough results yet): nothing.
    """
    if fail_threshold < 1 or ok_threshold < 1:
        raise ValueError("threshold must be at least 1")

    if incident_open:
        if _last_n_all(results, ok_threshold, value=True):
            return Action.RESOLVE
        return Action.NOTHING

    if _last_n_all(results, fail_threshold, value=False):
        return Action.OPEN
    return Action.NOTHING


def _last_n_all(results: Sequence[bool], n: int, *, value: bool) -> bool:
    """True if there are at least n results and the most recent n all equal value."""
    if len(results) < n:
        return False
    return all(r is value for r in results[-n:])
