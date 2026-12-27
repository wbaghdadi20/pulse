"""Who hears that an incident opened (docs/adr/0070). The routes an event can match
are read once; matching them runs no query. One function for real openings and for
whoever asks who would be told. Endings go to those told the opening
(notifications.services.notify_ending) and read no route."""

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from enum import StrEnum

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import F, OuterRef, Q

from notifications.models import DestinationStatus, Scope

from .models import (
    AlertMode,
    AlertRoute,
    Incident,
    Monitor,
    MonitorTag,
    RouteLayer,
    RouteTag,
)
from .reading import contact_may_read

SCOPE_OF = {
    RouteLayer.ORGANIZATION: Scope.ORGANIZATION,
    RouteLayer.PERSONAL: Scope.PERSONAL,
    RouteLayer.MONITOR: Scope.RESOURCE,
}


class NotRouted(StrEnum):
    """Why an opening is told to no primary destination: one of the organization's or the
    monitor's, by a route that is not a fallback."""

    NO_MATCHING_ROUTE = "no_matching_route"
    # A route matches; its destination is switched off, deleted or purged.
    DESTINATION_NOT_USABLE = "destination_not_usable"
    # The monitor overrides the organization's routes and has no enabled one itself.
    NO_OWN_ROUTE = "no_own_route"


@dataclass(frozen=True, slots=True)
class Event:
    """One incident of one monitor, real or supposed."""

    monitor_id: int
    team_id: int | None
    contact_id: int | None
    tag_ids: frozenset[int]
    severity: int
    kind: str
    mode: str


@dataclass(frozen=True, slots=True)
class Route:
    """An enabled route, as matching reads it."""

    id: int
    layer: str
    destination_id: int
    usable: bool  # its destination is active and not deleted
    member_id: int | None  # whose, of the personal layer
    is_fallback: bool
    monitor_id: int | None
    team_id: int | None
    contact_id: int | None
    tag_ids: frozenset[int]
    incident_kind: str
    min_severity: int

    def matches(self, event: Event) -> bool:
        """Every filter matches; an empty one matches anything, and tags match when
        the monitor has any of them."""
        return (
            self.monitor_id in (None, event.monitor_id)
            and self.team_id in (None, event.team_id)
            and self.contact_id in (None, event.contact_id)
            and self.incident_kind in ("", event.kind)
            and self.min_severity <= event.severity
            and (not self.tag_ids or not self.tag_ids.isdisjoint(event.tag_ids))
            and (self.layer != RouteLayer.PERSONAL or self._is_the_contacts(event))
        )

    def _is_the_contacts(self, event: Event) -> bool:
        return (
            self.member_id is not None
            and self.member_id == event.contact_id
            and contact_may_read(self.member_id)
        )


@dataclass(frozen=True, slots=True)
class Match:
    destination_id: int
    route_id: int
    layer: str
    fallback: bool


@dataclass(frozen=True, slots=True)
class Decision:
    # The primaries, or the backups in their place; and the contact's own.
    told: list[Match]
    reason: NotRouted | None  # None when a primary is told
    # Each matching fallback route not told now, usable or not: whom a later failure of
    # the primaries may tell. By route, so that one of two to a destination can go.
    standby: list[Match]

    @property
    def covered(self) -> bool:
        """Whether a destination that is not somebody's own is told."""
        return any(match.layer != RouteLayer.PERSONAL for match in self.told)


class Routes:
    """The enabled ones by whose they are: an event is compared with the
    organization's, its monitor's and its contact's, never with every monitor's."""

    def __init__(self, enabled: Iterable[Route]) -> None:
        self._enabled = sorted(enabled, key=lambda route: route.id)
        self._organizations: list[Route] = []
        self._backups: list[Route] = []
        self._of_monitor: defaultdict[int | None, list[Route]] = defaultdict(list)
        self._of_person: defaultdict[int | None, list[Route]] = defaultdict(list)
        for route in self._enabled:
            if route.layer == RouteLayer.MONITOR:
                self._of_monitor[route.monitor_id].append(route)
            elif route.layer == RouteLayer.PERSONAL:
                self._of_person[route.member_id].append(route)
            elif route.is_fallback:
                self._backups.append(route)
            else:
                self._organizations.append(route)

    @classmethod
    def for_events(cls, events: Iterable[Event]) -> Routes:
        """In one query: the organization's routes, the personal ones of these
        monitors' contacts and these monitors' own."""
        monitors, contacts = set(), set()
        for event in events:
            monitors.add(event.monitor_id)
            if event.contact_id is not None:
                contacts.add(event.contact_id)
        of_its_own_layer = Q()
        for layer, scope in SCOPE_OF.items():
            of_its_own_layer |= Q(layer=layer, destination__scope=scope)
        rows = (
            AlertRoute.objects.filter(of_its_own_layer, enabled=True)
            .filter(
                Q(layer=RouteLayer.ORGANIZATION)
                | Q(layer=RouteLayer.PERSONAL, destination__membership_id__in=contacts)
                | Q(layer=RouteLayer.MONITOR, monitor__in=monitors)
            )
            .values(
                "id",
                "layer",
                "destination_id",
                "is_fallback",
                "monitor_id",
                "team_id",
                "contact_id",
                "incident_kind",
                "min_severity",
                member_id=F("destination__membership_id"),
                destination_status=F("destination__status"),
                destination_deleted_at=F("destination__deleted_at"),
                tag_ids=ArraySubquery(
                    RouteTag.objects.filter(route=OuterRef("pk")).values("tag_id")
                ),
            )
        )
        return cls(
            [
                Route(
                    id=row["id"],
                    layer=row["layer"],
                    destination_id=row["destination_id"],
                    usable=row["destination_deleted_at"] is None
                    and row["destination_status"] == DestinationStatus.ACTIVE,
                    member_id=row["member_id"],
                    is_fallback=row["is_fallback"],
                    monitor_id=row["monitor_id"],
                    team_id=row["team_id"],
                    contact_id=row["contact_id"],
                    tag_ids=frozenset(row["tag_ids"]),
                    incident_kind=row["incident_kind"],
                    min_severity=row["min_severity"],
                )
                for row in rows
            ]
        )

    def decide(self, event: Event) -> Decision:
        """Filters come first, then whether a destination can be used: an alert that a
        filter leaves out is left out whatever became of the destination."""
        its_own = self._of_monitor.get(event.monitor_id, [])
        primaries = _matching(its_own, event)
        if event.mode == AlertMode.ADDITIVE:
            primaries += _matching(self._organizations, event)
        backups = _matching(self._backups, event)
        contacts = _matching(self._of_person.get(event.contact_id, []), event)

        reason = None
        shared = _usable(primaries)
        if not shared:
            if primaries:
                reason = NotRouted.DESTINATION_NOT_USABLE
            elif event.mode == AlertMode.OVERRIDE and not its_own:
                reason = NotRouted.NO_OWN_ROUTE
            else:
                reason, backups = NotRouted.NO_MATCHING_ROUTE, []
            shared = _usable(backups)
        told_now = {route.destination_id for route in shared}
        return Decision(
            told=_once_each(shared + _usable(contacts)),
            reason=reason,
            standby=[
                _match(route)
                for route in backups
                if route.destination_id not in told_now
            ],
        )

    def without(self, destination_id: int) -> Routes:
        """The same, had this destination been switched off."""
        return Routes(
            replace(route, usable=False)
            if route.destination_id == destination_id
            else route
            for route in self._enabled
        )


def _matching(routes: Iterable[Route], event: Event) -> list[Route]:
    return [route for route in routes if route.matches(event)]


def _usable(routes: Iterable[Route]) -> list[Route]:
    return [route for route in routes if route.usable]


def _match(route: Route) -> Match:
    return Match(route.destination_id, route.id, route.layer, route.is_fallback)


def _once_each(routes: Iterable[Route]) -> list[Match]:
    """In the order of their destinations, each by its oldest route."""
    by_destination: dict[int, Route] = {}
    for route in sorted(routes, key=lambda route: route.id):
        by_destination.setdefault(route.destination_id, route)
    return [_match(route) for _, route in sorted(by_destination.items())]


def event_of(incident: Incident) -> Event:
    (opening,) = openings([incident.monitor], incident.kind)
    return replace(opening, severity=incident.severity)


# What openings() reads of a monitor, for a query that reads nothing else.
MATCHED_FIELDS = ("team", "contact", "severity", "alert_mode")


def openings(monitors: Collection[Monitor], kind: str) -> list[Event]:
    """An incident of this kind opening now on each, at the monitor's severity. One
    query, for their tags."""
    tags: defaultdict[int, set[int]] = defaultdict(set)
    links = MonitorTag.objects.filter(monitor__in=[monitor.pk for monitor in monitors])
    for monitor_id, tag_id in links.values_list("monitor_id", "tag_id"):
        tags[monitor_id].add(tag_id)
    return [
        Event(
            monitor_id=monitor.pk,
            team_id=monitor.team_id,
            contact_id=monitor.contact_id,
            tag_ids=frozenset(tags[monitor.pk]),
            severity=monitor.severity,
            kind=kind,
            mode=monitor.alert_mode,
        )
        for monitor in monitors
    ]
