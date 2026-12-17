"""An operator's hold on an organization's slug (docs/adr/0059): held until
HELD_FOR_EVER, the release after a purge never takes it. Read with slug_holds."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from django.db import transaction

from . import lookup, operator_log, slugs
from .errors import InvalidSlug, UnknownOrganization
from .models import Organization
from .operator_log import OperatorAction
from .services import bounded_lock_waits
from .tenancy import in_public

log = logging.getLogger(__name__)

HELD_FOR_EVER = datetime(9999, 12, 31, tzinfo=UTC)


class State(StrEnum):
    ACTIVE = "active"
    DELETED = "deleted"
    PURGED = "purged"


@dataclass(frozen=True)
class Hold:
    slug: str
    public_id: uuid.UUID
    state: State
    until: datetime
    new: bool = True

    @property
    def for_ever(self) -> bool:
        return self.until == HELD_FOR_EVER


def hold(slug: str, *, reason: str, operator: str, ran_by: str) -> Hold:
    """On the row that has the slug, whatever its state. Held for ever already:
    nothing changes and nothing is recorded."""
    if problem := slugs.problem(slug):
        raise InvalidSlug(problem)
    with in_public(), transaction.atomic(), bounded_lock_waits():
        found = lookup.find(slug=slug)
        org = (
            None
            if found is None
            else Organization.objects.select_for_update(no_key=True)
            .filter(pk=found.pk)
            .first()
        )
        # The release may have taken it while the lock was awaited.
        if org is None or org.slug != slug:
            raise UnknownOrganization(slug)
        before = org.slug_held_until
        if before == HELD_FOR_EVER:
            return _hold_of(slug, org, new=False)
        Organization.objects.filter(pk=org.pk).update(slug_held_until=HELD_FOR_EVER)
        org.slug_held_until = HELD_FOR_EVER
        operator_log.record(
            operator,
            OperatorAction.SLUG_HELD,
            organization=org,
            changes={
                "reason": reason,
                "slug_held_until_before": None
                if before is None
                else before.isoformat(),
            },
            ran_by=ran_by,
        )
    log.info(
        "slug %s of organization %s held for ever: %s", slug, org.public_id, reason
    )
    return _hold_of(slug, org)


def holds() -> list[Hold]:
    """Every slug held and not released, by slug. Reads only."""
    with in_public():
        held = (
            Organization.objects.any_state()
            .filter(slug_held_until__isnull=False, slug_released_at__isnull=True)
            .order_by("slug")
        )
        return [_hold_of(org.slug, org) for org in held if org.slug is not None]


def _hold_of(slug: str, org: Organization, *, new: bool = True) -> Hold:
    assert org.slug_held_until is not None
    return Hold(slug, org.public_id, _state(org), org.slug_held_until, new)


def _state(org: Organization) -> State:
    if org.purged_at is not None:
        return State.PURGED
    if org.deleted_at is not None:
        return State.DELETED
    return State.ACTIVE
