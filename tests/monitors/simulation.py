"""A monitor checked by services.check_monitor on a simulated clock: only the probe and
the database clock are replaced. One letter per slot of its interval."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pytest

from monitors import incident_rules, retention, services
from monitors.models import Check, Incident, Monitor
from monitors.verdict import Observation

START = datetime(2026, 12, 1, tzinfo=UTC)
SLOW_MS = 900  # above the 800 ms a test sets as the threshold
VERY_SLOW_MS = 2500

ANSWERS = {
    "P": Observation(200, 12),
    "S": Observation(200, SLOW_MS),
    "V": Observation(200, VERY_SLOW_MS),
    "F": Observation(503, 12),
    "T": Observation(None, 5000, "timeout"),
}
LOST = "."
INVALID = "I"


class Simulate(Protocol):
    """`monitor`'s simulation; `hourly_job` rolls up and prunes before each check."""

    def __call__(
        self, monitor: Monitor, *, start: datetime = ..., hourly_job: bool = ...
    ) -> Simulation: ...


class Simulation:
    def __init__(self, monitor: Monitor, start: datetime, hourly_job: bool) -> None:
        self.pk = monitor.pk
        self.now = start
        self._hourly_job = hourly_job
        self._next = ANSWERS["P"]

    @property
    def monitor(self) -> Monitor:
        return Monitor.objects.select_related("team").get(pk=self.pk)

    def clock(self) -> datetime:
        return self.now

    def probe(self, monitor: Monitor) -> Observation:
        return self._next

    def checks(self, slots: str) -> Simulation:
        """P passes, S is slow, V slower, F gets a 503, T times out, . is lost, I is invalid."""
        for slot in slots:
            self.now += timedelta(seconds=self.monitor.interval_s)
            if self._hourly_job:
                retention.roll_up(self.now)
                retention.prune(self.now)
            if slot == INVALID:
                Check.objects.create(
                    monitor_id=self.pk,
                    checked_at=self.now,
                    outcome="invalid",
                    latency_ms=1,
                )
            elif slot != LOST:
                self._next = ANSWERS[slot]
                services.check_monitor(self.monitor)
        return self

    def change(self, **fields: object) -> Simulation:
        Monitor.objects.filter(pk=self.pk).update(**fields)
        return self

    def incidents(self, kind: str = Incident.Kind.AVAILABILITY) -> list[Incident]:
        return list(
            Incident.objects.filter(monitor_id=self.pk, kind=kind).order_by("opened_at")
        )

    def patterns(self, kind: str = Incident.Kind.AVAILABILITY) -> list[str | None]:
        return [incident.pattern for incident in self.incidents(kind)]

    def is_open(self, kind: str = Incident.Kind.AVAILABILITY) -> bool:
        incidents = self.incidents(kind)
        return bool(incidents) and incidents[-1].resolved_at is None


def simulator(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Simulation]:
    def simulate(
        monitor: Monitor, *, start: datetime = START, hourly_job: bool = False
    ) -> Simulation:
        simulation = Simulation(monitor, start, hourly_job)
        monkeypatch.setattr(services, "probe", simulation.probe)
        for module in (services, incident_rules):
            monkeypatch.setattr(module, "database_clock", simulation.clock)
        return simulation

    return simulate
