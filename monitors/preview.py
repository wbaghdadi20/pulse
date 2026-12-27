"""Who would be told if an incident opened now (docs/adr/0070), matched by what a real
opening is matched by (monitors/routing.py). It is about the next opening: an incident
that is open already ends to those told it opened, and in a maintenance window none
opens."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from enum import StrEnum

from notifications.models import Destination
from orgs import policy
from orgs.policy import Action, Actor

from . import routing
from .models import IncidentKind, Monitor
from .routing import Decision, Match, NotRouted, Routes


class Coverage(StrEnum):
    """Who is told of an opening, somebody's own destination left out."""

    PRIMARY = "primary"
    FALLBACK = "fallback"  # in place of the primaries
    NONE = "none"


@dataclass(frozen=True, slots=True)
class Told:
    destination: Destination
    layer: str
    route_id: int
    fallback: bool


@dataclass(frozen=True, slots=True)
class KindPreview:
    """One kind of incident. `destinations` are those told that the caller may know of;
    `personal_not_shown` counts the others, each somebody else's own. `standby` are the
    usable backups that hear if every primary fails."""

    incident_kind: str
    coverage: Coverage
    reason: NotRouted | None
    destinations: list[Told]
    standby: list[Told]
    personal_not_shown: int


def who_is_told(monitor: Monitor, caller: Actor) -> list[KindPreview]:
    """For each kind of incident, at the monitor's severity."""
    (event,) = routing.openings([monitor], IncidentKind.AVAILABILITY)
    events = [replace(event, kind=kind) for kind in IncidentKind]
    routes = Routes.for_events(events)
    decisions = {event.kind: routes.decide(event) for event in events}
    named = _destinations(
        match
        for decision in decisions.values()
        for match in decision.told + decision.standby
    )
    return [
        _shown(kind, decision, named, caller) for kind, decision in decisions.items()
    ]


def unrouted(monitors: Collection[Monitor]) -> set[int]:
    """The ids of those whose availability incident would be told to no destination of
    the organization or of the monitor, in two queries however many they are."""
    if not monitors:
        return set()
    events = routing.openings(monitors, IncidentKind.AVAILABILITY)
    routes = Routes.for_events(events)
    return {event.monitor_id for event in events if not routes.decide(event).covered}


def covered_only_by(destination_id: int) -> int:
    """How many monitors `unrouted` would add, had this destination been switched off:
    the organization's monitors decided twice, in three queries."""
    monitors = Monitor.objects.only(*routing.MATCHED_FIELDS)
    events = routing.openings(monitors, IncidentKind.AVAILABILITY)
    routes = Routes.for_events(events)
    without = routes.without(destination_id)
    return sum(
        routes.decide(event).covered and not without.decide(event).covered
        for event in events
    )


def _destinations(matches: Iterable[Match]) -> dict[int, Destination]:
    """Read without where they point: no reader of a monitor is shown that."""
    return Destination.objects.only(
        "name",
        "type",
        "scope",
        "membership_id",
        "status",
        "deleted_at",
        "last_outcome",
        "last_outcome_at",
        "last_outcome_reason",
        "health_since",
    ).in_bulk({match.destination_id for match in matches})


def _shown(
    kind: str, decision: Decision, named: dict[int, Destination], caller: Actor
) -> KindPreview:
    told = _named(decision.told, named)
    shown = [each for each in told if _may_know(caller, each.destination)]
    return KindPreview(
        incident_kind=kind,
        coverage=_coverage(decision),
        reason=decision.reason,
        destinations=shown,
        standby=[
            backup
            for backup in _named(decision.standby, named)
            if backup.destination.usable
        ],
        personal_not_shown=len(told) - len(shown),
    )


def _named(matches: Iterable[Match], named: dict[int, Destination]) -> list[Told]:
    """Each destination once, by its oldest route, in the order of their ids. One
    purged since the routes were read is left out."""
    oldest: dict[int, Match] = {}
    for match in sorted(matches, key=lambda match: match.route_id):
        oldest.setdefault(match.destination_id, match)
    return [
        Told(named[pk], match.layer, match.route_id, match.fallback)
        for pk, match in sorted(oldest.items())
        if pk in named
    ]


def _coverage(decision: Decision) -> Coverage:
    if decision.reason is None:
        return Coverage.PRIMARY
    return Coverage.FALLBACK if decision.covered else Coverage.NONE


def _may_know(caller: Actor, destination: Destination) -> bool:
    """Everybody knows the organization's and a monitor's own. A personal one is its
    person's, and whoever manages destinations'."""
    if destination.membership_id is None:
        return True
    return destination.membership_id == caller.membership_id or policy.allows(
        caller, Action.MANAGE_DESTINATIONS
    )
