"""What a check's observation means under its monitor's rules. Pure: no I/O.

Decided once, when the check is saved, and stored with it: docs/adr/0037.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from .models import Check, CheckOutcome, Incident, Monitor

# RFC 9110 calls them invalid.
INVALID_CODES = range(600, 1000)
# A worker short of CPU stops again and again, mostly for less (docs/adr/0010).
PAUSE_AT_LEAST_MS = 200


@dataclass(frozen=True)
class Observation:
    """What the probe saw. `transport_error`: why no answer was read (timeout, dns,
    connection_refused, blocked, tls or error). `assertions_held`: None when the monitor
    has none or no answer was read. `stood_still_ms`: the longest time the worker itself
    did not run while it waited (docs/adr/0010)."""

    status_code: int | None
    latency_ms: int
    transport_error: str | None = None
    assertions_held: bool | None = None
    stood_still_ms: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Verdict:
    outcome: str
    error_type: str | None


def judge(
    observation: Observation, monitor: Monitor, threshold_ms: int | None
) -> Verdict:
    if observation.transport_error is not None:
        return _down(observation.transport_error)
    if observation.latency_ms > monitor.timeout_s * 1000:
        return _down(Check.ErrorType.TIMEOUT)
    if observation.status_code in INVALID_CODES:
        return _down(Check.ErrorType.WRONG_STATUS)
    if monitor.assertions:
        if not observation.assertions_held:
            return _down(Check.ErrorType.ASSERTION_FAILED)
    elif not _expected(observation.status_code, monitor):
        return _down(Check.ErrorType.WRONG_STATUS)
    if threshold_ms is not None and observation.latency_ms > threshold_ms:
        return Verdict(CheckOutcome.DEGRADED, None)
    return Verdict(CheckOutcome.UP, None)


def may_be_our_pause(found: Verdict, observation: Observation) -> bool:
    """The verdict is about time, and the worker stood still for more of the probe
    than it ran: a healthy target could have got it too (docs/adr/0010)."""
    too_late = (
        found.outcome == CheckOutcome.DEGRADED
        or found.error_type == Check.ErrorType.TIMEOUT
    )
    paused = observation.stood_still_ms >= PAUSE_AT_LEAST_MS
    return (
        too_late and paused and observation.stood_still_ms > observation.latency_ms / 2
    )


def passed(outcome: str) -> bool:
    return outcome in (CheckOutcome.UP, CheckOutcome.DEGRADED)


def fast_answers(outcomes: Sequence[str]) -> list[bool]:
    """What the latency rule reads: the correct answers only, true when not slow."""
    return [outcome == CheckOutcome.UP for outcome in outcomes if passed(outcome)]


def opened_before_window(incident: Incident | None, monitor: Monitor) -> bool:
    started = monitor.maintenance_started_at
    return incident is not None and started is not None and incident.opened_at < started


def during_maintenance(
    monitor: Monitor, checked_at: datetime, open_availability: Incident | None
) -> bool:
    """In a window, unless an outage that began before it is still open: that one
    counts in uptime, as the status page still shows it."""
    return monitor.in_maintenance(checked_at) and not opened_before_window(
        open_availability, monitor
    )


def _expected(status_code: int | None, monitor: Monitor) -> bool:
    if status_code is None:
        return False
    return (
        status_code in monitor.expected_status_codes
        or f"{status_code // 100}xx" in monitor.expected_status_classes
    )


def _down(error_type: str) -> Verdict:
    return Verdict(CheckOutcome.DOWN, error_type)
