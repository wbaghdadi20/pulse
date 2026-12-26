import pytest

from tests.monitors.simulation import Simulate, simulator


@pytest.fixture
def simulate(monkeypatch, settings) -> Simulate:
    """`simulate(monitor)` with N = 3, M = 2 and raw checks kept 7 days."""
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2
    settings.PULSE_RAW_CHECK_DAYS = 7
    return simulator(monkeypatch)
