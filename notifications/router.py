"""What notifications asks of the app that owns the routes, and imports nothing of
(docs/adr/0070). That app registers itself at start, as a renderer does in messages."""

from typing import Any, Protocol

from django.db.models import QuerySet

from orgs.policy import Actor

from .models import Destination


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
