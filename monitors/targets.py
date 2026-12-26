"""An availability target judged against a ratio of the reliability report, and its
error budget (docs/adr/0060). Exact fractions throughout: a figure is rounded only
when shown, always against the target, and the verdict never reads a rounded one."""

import math
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .uptime import Time, minutes_down_to, minutes_up_to

INSUFFICIENT_COVERAGE = "insufficient_coverage"
ESTIMATED_TIME = "estimated_time"


def judge_team(
    availability: Fraction | None, target: Decimal, *, low: bool, estimated: bool
) -> dict[str, Any]:
    """The verdict and budget of a team's mean availability. `low`: one of its
    monitors was observed too little; `estimated`: some of the time was not measured."""
    met = None
    used = left = None
    if availability is not None:
        if not low and not estimated:
            met = availability >= Fraction(target) / 100
        used_hundredths = math.ceil((1 - availability) / _allowed(target) * 10000)
        used = used_hundredths / 100
        left = (10000 - used_hundredths) / 100
    reason = None
    if met is None:
        only_estimated = estimated and not low and availability is not None
        reason = ESTIMATED_TIME if only_estimated else INSUFFICIENT_COVERAGE
    return {
        "availability_target": f"{target:.3f}",
        "met": met,
        "reason": reason,
        "budget_used_percent": used,
        "budget_percent_left": left,
    }


def judge_monitor(
    time: Time, target: Decimal, *, low: bool, estimated: bool
) -> dict[str, Any]:
    """As judge_team, with the budget in minutes of the time it was observed."""
    budget = down = None
    if time.judged_ms:
        budget = minutes_down_to(_allowed(target) * time.judged_ms)
        down = minutes_up_to(time.down_ms)
    return {
        **judge_team(time.availability, target, low=low, estimated=estimated),
        "budget_minutes": budget,
        "down_minutes": down,
        "unobserved_minutes": minutes_up_to(time.unobserved_ms),
    }


def _allowed(target: Decimal) -> Fraction:
    """The share of judged time that may be down."""
    return (100 - Fraction(target)) / 100
