"""The slow-response threshold that applies to a monitor: its own, else its team's
default (docs/adr/0038)."""

from dataclasses import dataclass

from django.db import models

from .models import Monitor


class ThresholdSource(models.TextChoices):
    MONITOR = "monitor"
    TEAM = "team"


@dataclass(frozen=True)
class Threshold:
    ms: int
    source: str

    def __str__(self) -> str:
        where = "team default" if self.source == ThresholdSource.TEAM else "monitor"
        return f"{self.ms} ms ({where})"


def degraded_latency(monitor: Monitor) -> Threshold | None:
    """None when neither is set. Reads `monitor.team`: load it with the monitor."""
    if monitor.degraded_latency_ms is not None:
        return Threshold(monitor.degraded_latency_ms, ThresholdSource.MONITOR)
    team = monitor.team
    if team is not None and team.degraded_latency_ms is not None:
        return Threshold(team.degraded_latency_ms, ThresholdSource.TEAM)
    return None
