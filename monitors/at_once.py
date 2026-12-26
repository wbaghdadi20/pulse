"""How many "check now" run at once: each keeps an API process waiting for someone
else's server. Why, and the numbers: docs/adr/0010-check-deadline.md."""

from collections.abc import Iterator
from contextlib import contextmanager

from core import places
from orgs.models import Organization
from orgs.tenancy import current_schema

# First key of pg_advisory_lock's two-key form; the second is the organization's id.
ORGANIZATION_LOCK = 7_011_991
WAITS = places.Waits(limit="checks_now_at_once", refused="check_now_refused")


@contextmanager
def place_for_a_check_now() -> Iterator[None]:
    """One per organization, and one of the places for requests that wait; with none
    free, TooManyAttemptsError."""
    organization = Organization.objects.only("pk").get(schema_name=current_schema())
    with (
        places.one_of(
            "organization", ORGANIZATION_LOCK, [organization.pk % 2**31], WAITS
        ),
        places.process_place(WAITS),
    ):
        yield
