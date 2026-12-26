"""What state a monitor is in, and how long a result stays fresh: one rule, read by
the status page and the monitor API (docs/adr/0047-truthful-status.md)."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db import models
from django.db.models import (
    Case,
    CharField,
    DateTimeField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Greatest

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


def _fresh_since(now: datetime) -> ExpressionWrapper[Any]:
    """In SQL: a result from before this is stale at `now`."""
    limit = ExpressionWrapper(
        freshness_limit_s() * Value(timedelta(seconds=1)), output_field=DurationField()
    )
    return ExpressionWrapper(
        Value(now, output_field=DateTimeField()) - limit, output_field=DateTimeField()
    )


def stale(now: datetime) -> Q:
    """not is_fresh() in SQL."""
    return Q(last_checked_at__isnull=True) | Q(last_checked_at__lt=_fresh_since(now))


def expected_since() -> Coalesce:
    """From when a monitor is checked: the annotation `since` that expected_fresh() and
    result_due() read."""
    return Coalesce("restored_at", "created_at")


def expected_fresh(now: datetime) -> Q:
    """Should have a fresh result by now: not in maintenance, and checked for longer
    than its freshness limit. For a query with the annotation `since`."""
    return Q(
        Q(maintenance_until__isnull=True) | Q(maintenance_until__lte=now),
        since__lte=_fresh_since(now),
    )


def result_due() -> ExpressionWrapper[Any]:
    """When the next result was due: one interval after the last, or after the start.
    For a query with the annotation `since`."""
    interval = ExpressionWrapper(
        F("interval_s") * Value(timedelta(seconds=1)), output_field=DurationField()
    )
    return ExpressionWrapper(
        Greatest("last_checked_at", "since") + interval, output_field=DateTimeField()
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


def state_in_sql(now: datetime) -> Case:
    """state_of()'s state, for a query over monitors; a test holds the two together."""

    def has_open(kind: str) -> Exists:
        return Exists(
            Incident.objects.filter(
                monitor_id=OuterRef("pk"), kind=kind, resolved_at__isnull=True
            )
        )

    return Case(
        When(has_open(Incident.Kind.AVAILABILITY), then=Value(State.DOWN)),
        When(has_open(Incident.Kind.LATENCY), then=Value(State.DEGRADED)),
        When(maintenance_until__gt=now, then=Value(State.MAINTENANCE)),
        When(stale(now), then=Value(State.UNKNOWN)),
        default=Value(State.UP),
        output_field=CharField(),
    )
