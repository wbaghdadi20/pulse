"""What state a monitor is in, and how long a result stays fresh: one rule, read by
the status page and the monitor API (docs/adr/0047-truthful-status.md)."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import models
from django.db.models import F, IntegerField, Value
from django.db.models.functions import Greatest

from .models import Incident, Monitor

FRESHNESS_INTERVALS = 3
FRESHNESS_FLOOR = timedelta(seconds=180)
FRESHNESS_FLOOR_S = int(FRESHNESS_FLOOR.total_seconds())


class State(models.TextChoices):
    """A monitor's state. Values may be added."""

    UP = "up"
    DEGRADED = "degraded"
    MAINTENANCE = "maintenance"
    DOWN = "down"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Status:
    state: State
    stale: bool
    not_checked_since: datetime | None


def freshness_limit(monitor: Monitor) -> timedelta:
    return max(
        FRESHNESS_INTERVALS * timedelta(seconds=monitor.interval_s), FRESHNESS_FLOOR
    )


def freshness_limit_s() -> Greatest:
    """freshness_limit() in SQL, in seconds, for a query over monitors."""
    return Greatest(
        F("interval_s") * FRESHNESS_INTERVALS,
        Value(FRESHNESS_FLOOR_S),
        output_field=IntegerField(),
    )


def is_fresh(monitor: Monitor, now: datetime) -> bool:
    checked = monitor.last_checked_at
    return checked is not None and now - checked <= freshness_limit(monitor)


def state_of(monitor: Monitor, open_kinds: Collection[str], now: datetime) -> Status:
    """An open incident wins over a window (docs/adr/0038), and both over not
    knowing: an incident stays open while nobody checks, and is then stale."""
    fresh = is_fresh(monitor, now)
    if Incident.Kind.AVAILABILITY in open_kinds:
        state = State.DOWN
    elif Incident.Kind.LATENCY in open_kinds:
        state = State.DEGRADED
    elif monitor.in_maintenance(now):
        state = State.MAINTENANCE
    elif not fresh:
        state = State.UNKNOWN
    else:
        state = State.UP
    stale = state in (State.DOWN, State.DEGRADED) and not fresh
    shown = state == State.UNKNOWN or stale
    return Status(state, stale, monitor.last_checked_at if shown else None)
