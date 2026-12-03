"""What a check's observation means under its monitor's rules. Pure: no I/O.

Decided once, when the check is saved, and stored with it: docs/adr/0037.
"""

from dataclasses import dataclass

from .models import Check, CheckOutcome, Monitor

# RFC 9110 calls them invalid.
INVALID_CODES = range(600, 1000)


@dataclass(frozen=True)
class Observation:
    """What the probe saw. `transport_error`: why no answer was read (timeout, dns,
    connection_refused, blocked or error). `assertions_held`: None when the monitor
    has none or no answer was read."""

    status_code: int | None
    latency_ms: int
    transport_error: str | None = None
    assertions_held: bool | None = None


@dataclass(frozen=True)
class Verdict:
    outcome: str
    error_type: str | None


def judge(observation: Observation, monitor: Monitor) -> Verdict:
    if observation.transport_error is not None:
        return _down(observation.transport_error)
    if observation.latency_ms > monitor.timeout_s * 1000:
        return _down(Check.ErrorType.TIMEOUT)
    if observation.status_code in INVALID_CODES:
        return _down(Check.ErrorType.WRONG_STATUS)
    if monitor.assertions:
        if not observation.assertions_held:
            return _down(Check.ErrorType.ASSERTION_FAILED)
    elif observation.status_code != monitor.expected_status:
        return _down(Check.ErrorType.WRONG_STATUS)
    return Verdict(CheckOutcome.UP, None)


def passed(outcome: str) -> bool:
    return outcome != CheckOutcome.DOWN


def _down(error_type: str) -> Verdict:
    return Verdict(CheckOutcome.DOWN, error_type)
