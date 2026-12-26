"""An availability target judged against a ratio of the reliability report, and its
error budget (docs/adr/0060). Exact fractions throughout: a figure is rounded only
when shown, always against the target, and the verdict never reads a rounded one."""

import math
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .uptime import Time, minutes_down_to, minutes_up_to

INSUFFICIENT_COVERAGE = "insufficient_coverage"


def judge_team(
    availability: Fraction | None, target: Decimal | None, low: bool
) -> dict[str, Any] | None:
    """The verdict and budget of a team's mean availability; null without a target."""
    if target is None:
        return None
    return _judged(availability, target, low)


def judge_monitor(
    time: Time, target: Decimal | None, low: bool
) -> dict[str, Any] | None:
    """As judge_team, with the budget in minutes of the time it was observed."""
    if target is None:
        return None
    budget = down = None
    if time.judged_ms:
        budget = minutes_down_to(_allowed(target) * time.judged_ms)
        down = minutes_up_to(time.down_ms)
    return {
        **_judged(time.availability, target, low),
        "budget_minutes": budget,
        "down_minutes": down,
        "unobserved_minutes": minutes_up_to(time.unobserved_ms),
    }


def _judged(
    availability: Fraction | None, target: Decimal, low: bool
) -> dict[str, Any]:
    met = None
    used = left = None
    if availability is not None:
        if not low:
            met = availability >= Fraction(target) / 100
        used_hundredths = math.ceil((1 - availability) / _allowed(target) * 10000)
        used = used_hundredths / 100
        left = (10000 - used_hundredths) / 100
    return {
        "availability_target": f"{target:.3f}",
        "met": met,
        "reason": INSUFFICIENT_COVERAGE if met is None else None,
        "budget_used_percent": used,
        "budget_percent_left": left,
    }


def _allowed(target: Decimal) -> Fraction:
    """The share of judged time that may be down."""
    return (100 - Fraction(target)) / 100
