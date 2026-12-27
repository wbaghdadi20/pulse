"""What notifications asks of the app that owns the routes, and imports nothing of
(docs/adr/0070). That app registers itself at start, as a renderer does in messages."""

from dataclasses import dataclass
from typing import Any, Protocol

from django.db.models import QuerySet

from orgs.policy import Actor

from .models import Destination


@dataclass(frozen=True, slots=True)
class RouteCounts:
    """The enabled routes that send to a destination."""

    routes: int
    fallback_routes: int  # of them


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


_registered: list[Router] = []


def register(router: Router) -> None:
    if _registered:
        raise ValueError("a router is registered already")
    _registered.append(router)


def router() -> Router:
    (registered,) = _registered
    return registered
