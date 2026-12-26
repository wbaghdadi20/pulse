"""Who hears that an incident opened (docs/adr/0070). The routes an event can match
are read once; matching them runs no query. One function for real openings and for
whoever asks who would be told. Endings go to those told the opening
(notifications.services.notify_ending) and read no route."""

from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import F, OuterRef, Q

from notifications.models import DestinationStatus, Scope

from .models import AlertMode, AlertRoute, Incident, MonitorTag, RouteLayer, RouteTag
from .reading import contact_may_read

SCOPE_OF = {
    RouteLayer.ORGANIZATION: Scope.ORGANIZATION,
    RouteLayer.PERSONAL: Scope.PERSONAL,
    RouteLayer.MONITOR: Scope.RESOURCE,
}


class NotRouted(StrEnum):
    """Why an opening reaches nobody."""

    NO_MATCHING_ROUTE = "no_matching_route"
    # A route matches; its destination is switched off or deleted.
    DESTINATION_NOT_USABLE = "destination_not_usable"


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


class Routes:
    def __init__(self, enabled: Collection[Route]) -> None:
        self._enabled = sorted(enabled, key=lambda route: route.id)
        self._usable = [route for route in self._enabled if route.usable]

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
            .annotate(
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
                    id=row.pk,
                    layer=row.layer,
                    destination_id=row.destination_id,
                    usable=row.destination_deleted_at is None
                    and row.destination_status == DestinationStatus.ACTIVE,
                    member_id=row.member_id,
                    is_fallback=row.is_fallback,
                    monitor_id=row.monitor_id,
                    team_id=row.team_id,
                    contact_id=row.contact_id,
                    tag_ids=frozenset(row.tag_ids),
                    incident_kind=row.incident_kind,
                    min_severity=row.min_severity,
                )
                for row in rows
            ]
        )

    def matched(self, event: Event) -> list[Match]:
        """Who its opening goes to, once each, by destination."""
        return _once_each(_at_the_opening(self._usable, event))

    def fallback(self, event: Event) -> list[Match]:
        return _once_each(_fallback(self._usable, event))

    def why_none(self, event: Event) -> NotRouted | None:
        """None when it reaches somebody."""
        if self.matched(event):
            return None
        if any(_at_the_opening(self._enabled, event)):
            return NotRouted.DESTINATION_NOT_USABLE
        return NotRouted.NO_MATCHING_ROUTE


def _at_the_opening(routes: Collection[Route], event: Event) -> Iterator[Route]:
    """The monitor's own and its contact's always; the organization's unless the
    monitor overrides them. Then its fallback routes stand in, but only while it has
    no route of its own: one that a filter leaves out was left out on purpose."""
    for route in routes:
        if route.layer != RouteLayer.ORGANIZATION and route.matches(event):
            yield route
    if event.mode == AlertMode.ADDITIVE:
        for route in routes:
            if (
                route.layer == RouteLayer.ORGANIZATION
                and not route.is_fallback
                and route.matches(event)
            ):
                yield route
    elif not any(
        route.layer == RouteLayer.MONITOR and route.monitor_id == event.monitor_id
        for route in routes
    ):
        yield from _fallback(routes, event)


def _fallback(routes: Collection[Route], event: Event) -> Iterator[Route]:
    return (route for route in routes if route.is_fallback and route.matches(event))


def _once_each(routes: Iterable[Route]) -> list[Match]:
    """In the order of their destinations, each by its oldest route."""
    by_destination: dict[int, Route] = {}
    for route in sorted(routes, key=lambda route: route.id):
        by_destination.setdefault(route.destination_id, route)
    return [
        Match(destination_id, route.id, route.layer, route.is_fallback)
        for destination_id, route in sorted(by_destination.items())
    ]


def event_of(incident: Incident) -> Event:
    monitor = incident.monitor
    tags = MonitorTag.objects.filter(monitor=monitor).values_list("tag_id", flat=True)
    return Event(
        monitor_id=monitor.pk,
        team_id=monitor.team_id,
        contact_id=monitor.contact_id,
        tag_ids=frozenset(tags),
        severity=incident.severity,
        kind=incident.kind,
        mode=monitor.alert_mode,
    )
