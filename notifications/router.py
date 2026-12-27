"""What notifications asks of the app that owns the routes, and imports nothing of
(docs/adr/0070). That app registers itself at start, as a renderer does in messages."""

from dataclasses import dataclass
from typing import Any, Protocol

from django.db.models import QuerySet

from orgs.policy import Actor

from .models import Destination, NoFallback


@dataclass(frozen=True, slots=True)
class RouteCounts:
    """The enabled routes that send to a destination."""

    routes: int
    fallback_routes: int  # of them


@dataclass(frozen=True, slots=True)
class Backups:
    """Whom an opening's fallback tells; with nobody to tell, why."""

    destination_ids: list[int]
    reason: NoFallback | None


class Router(Protocol):
    def destination_created(
        self, actor: Actor, destination: Destination, first: bool
    ) -> None:
        """In its transaction, under the organization's lock. `first`: the
        organization has no other."""

    def destinations_named(self) -> QuerySet[Any]:
        """The ids of the destinations some route sends to."""

    def destinations_routed(self) -> QuerySet[Any]:
        """The ids of the destinations an enabled route sends to: any other gets no
        alert."""

    def routes_to(self, destination: Destination) -> RouteCounts:
        """With it locked, exact for a new route, which takes the same lock."""

    def uncovered_without(self, destination_id: int) -> int:
        """How many monitors only this destination covers. It reads every monitor: call
        it before a transaction, so that no lock waits for it."""

    def lock_routes_to(self, destination: Destination) -> None:
        """Before its deliveries are locked: routes come first."""

    def destination_leaving(self, destination: Destination) -> int:
        """Its purge, holding it: deletes a person's routes to it, and answers how
        many still name its row."""

    def openings_under_way(self) -> QuerySet[Any]:
        """The ids of the opening notifications of what has not ended."""

    def standing_by(self, destination: Destination) -> QuerySet[Any]:
        """Of those, the ones that chose this destination as a backup."""

    def fallback_for(self, notification_id: int) -> Backups | None:
        """In the caller's transaction, holding what this opening is about, so its
        end waits: of the backups chosen when it opened, those still to be told. None,
        without waiting, when it ended, another transaction holds it, or it is no
        opening."""


_registered: list[Router] = []


def register(router: Router) -> None:
    if _registered:
        raise ValueError("a router is registered already")
    _registered.append(router)


def router() -> Router:
    (registered,) = _registered
    return registered
