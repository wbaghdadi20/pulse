"""Where a destination belongs: the organization, one person or one monitor. The
services are the same for each and take the place they act in (docs/adr/0046)."""

from collections.abc import Callable
from dataclasses import dataclass

from django.db.models import Q

from orgs import policy
from orgs.policy import Action, Actor, Use

from .models import Destination, Scope


def _nothing_more(destination: Destination) -> None:
    pass


@dataclass(frozen=True)
class Place:
    """Which destinations a call is about, and who may act on them. A destination
    elsewhere is not found."""

    scope: Scope
    # Raises unless the actor may.
    authorize: Callable[[Actor], None]
    # The action whose uses need a recent password here (policy.RECENT_PASSWORD).
    password_as: Action = Action.MANAGE_DESTINATIONS
    # A person's: whose. A new one is theirs.
    membership_id: int | None = None
    # A monitor's: which ones. On the destination itself or in a subquery, never a
    # join: the services lock what they find, and would lock the joined row too.
    among: Q | None = None
    # Called in the transaction that makes or restores one, once it is written: what
    # else the place writes for it, or its refusal.
    arrived: Callable[[Destination], None] = _nothing_more

    def __post_init__(self) -> None:
        if (self.scope == Scope.PERSONAL) != (self.membership_id is not None):
            raise ValueError("A person's place names the person, and no other does.")
        if (self.scope == Scope.RESOURCE) != bool(self.among):
            raise ValueError("A monitor's place says which ones, and no other does.")

    @property
    def rows(self) -> Q:
        rows = Q(scope=self.scope)
        if self.membership_id is not None:
            rows &= Q(membership_id=self.membership_id)
        if self.among is not None:
            rows &= self.among
        return rows

    def require_recent_password(self, use: Use, *, recent: bool) -> None:
        policy.require_recent_password(self.password_as, use, recent=recent)


ORGANIZATION = Place(
    Scope.ORGANIZATION,
    lambda actor: policy.require(actor, Action.MANAGE_DESTINATIONS),
)
