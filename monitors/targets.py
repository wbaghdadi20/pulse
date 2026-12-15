"""An availability target judged against a ratio of the reliability report, and its
error budget (docs/adr/0060). Exact fractions throughout: a figure is rounded only
when shown, always against the target, and the verdict never reads a rounded one."""

import math
from decimal import Decimal
from fractions import Fraction
from typing import Any

INSUFFICIENT_COVERAGE = "insufficient_coverage"


def judge_team(
    availability: Fraction | None, target: Decimal | None, low: bool
) -> dict[str, Any] | None:
    """The verdict and budget of a team's mean availability; null without a target."""
    if target is None:
        return None
    return _judged(availability, target, low)


def judge_monitor(
    availability: Fraction | None,
    target: Decimal | None,
    low: bool,
    *,
    hours_covered: int,
    hours_counted: int,
) -> dict[str, Any] | None:
    """As judge_team, with the budget in minutes of the hours it was observed."""
    if target is None:
        return None
    observed = hours_covered * 60
    budget = down = None
    if availability is not None:
        budget = _floored(_allowed(target) * observed)
        down = _ceiled((1 - availability) * observed)
    return {
        **_judged(availability, target, low),
        "budget_minutes": budget,
        "down_minutes": down,
        "unobserved_minutes": (hours_counted - hours_covered) * 60,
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
    """The share of judged checks that may be down."""
    return (100 - Fraction(target)) / 100


def _floored(value: Fraction) -> float:
    return math.floor(value * 100) / 100


def _ceiled(value: Fraction) -> float:
    return math.ceil(value * 100) / 100
