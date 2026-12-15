"""What a check's observation means under its monitor's rules. Pure: no I/O.

Decided once, when the check is saved, and stored with it: docs/adr/0037.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from .models import Check, CheckOutcome, Incident, Monitor

# RFC 9110 calls them invalid.
INVALID_CODES = range(600, 1000)


@dataclass(frozen=True)
class Observation:
    """What the probe saw. `transport_error`: why no answer was read (timeout, dns,
    connection_refused, blocked, tls or error). `assertions_held`: None when the monitor
    has none or no answer was read. `address`: the one the request went to, None
    when there was none. `connection_failed`: no answer began, for a reason Pulse's
    own network could cause too (docs/adr/0057)."""

    status_code: int | None
    latency_ms: int
    transport_error: str | None = None
    assertions_held: bool | None = None
    address: str | None = None
    connection_failed: bool = False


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


def pulse_side(found: Verdict, observation: Observation, path_works: bool) -> Verdict:
    """A connection failure while Pulse's own path to that network failed too judges
    nothing: `invalid`, with what was observed kept."""
    if observation.connection_failed and not path_works:
        return Verdict(CheckOutcome.INVALID, found.error_type)
    return found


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
