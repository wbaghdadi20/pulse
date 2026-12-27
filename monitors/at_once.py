"""How many "check now", long reports and status page builds run at once: each keeps an
API process. Why, and the numbers: docs/adr/0010-check-deadline.md, part 6 of
docs/adr/0065-reports-by-time.md for reports, docs/adr/0072-status-page-builds.md for
builds."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager

from core import places
from orgs.models import Organization
from orgs.tenancy import current_schema

# First keys of pg_advisory_lock's two-key form; the second is the organization's id.
ORGANIZATION_LOCK = 7_011_991
REPORT_LOCK = 7_011_993
STATUS_LOCK = 7_011_994
WAITS = places.Waits(limit="checks_now_at_once", refused="check_now_refused")
REPORTS = places.Waits(limit="long_reports_at_once", refused="long_report_refused")

STATUS_BUILDS = places.Waits(
    limit="status_builds_at_once", refused="status_build_refused", leaves_one=True
)


def place_for_a_check_now() -> AbstractContextManager[None]:
    return _place(ORGANIZATION_LOCK, WAITS)


def place_for_a_long_report() -> AbstractContextManager[None]:
    return _place(REPORT_LOCK, REPORTS)


def the_only_status_build() -> AbstractContextManager[bool]:
    """Whether this request may build the organization's page: False while another
    does."""
    return places.held_if_free(STATUS_LOCK, _organization_key())


def place_for_a_long_status_build() -> AbstractContextManager[None]:
    """Inside the_only_status_build()."""
    return places.process_place(STATUS_BUILDS)


def _organization_key() -> int:
    pk: int = Organization.objects.values_list("pk", flat=True).get(
        schema_name=current_schema()
    )
    return pk % 2**31


@contextmanager
def _place(lock: int, waits: places.Waits) -> Iterator[None]:
    """One per organization, and one of the places for requests that keep a process;
    with none free, TooManyAttemptsError."""
    with (
        places.one_of("organization", lock, [_organization_key()], waits),
        places.process_place(waits),
    ):
        yield
