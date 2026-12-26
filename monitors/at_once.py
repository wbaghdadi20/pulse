"""How many "check now" and how many long reports run at once: each keeps an API
process. Why, and the numbers: docs/adr/0010-check-deadline.md, and part 6 of
docs/adr/0065-reports-by-time.md for reports."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager

from core import places
from orgs.models import Organization
from orgs.tenancy import current_schema

# First keys of pg_advisory_lock's two-key form; the second is the organization's id.
ORGANIZATION_LOCK = 7_011_991
REPORT_LOCK = 7_011_993
WAITS = places.Waits(limit="checks_now_at_once", refused="check_now_refused")
REPORTS = places.Waits(limit="long_reports_at_once", refused="long_report_refused")


def place_for_a_check_now() -> AbstractContextManager[None]:
    return _place(ORGANIZATION_LOCK, WAITS)


def place_for_a_long_report() -> AbstractContextManager[None]:
    return _place(REPORT_LOCK, REPORTS)


@contextmanager
def _place(lock: int, waits: places.Waits) -> Iterator[None]:
    """One per organization, and one of the places for requests that keep a process;
    with none free, TooManyAttemptsError."""
    organization = Organization.objects.only("pk").get(schema_name=current_schema())
    with (
        places.one_of("organization", lock, [organization.pk % 2**31], waits),
        places.process_place(waits),
    ):
        yield
