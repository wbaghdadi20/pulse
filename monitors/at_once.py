"""How many "check now" run at once: each keeps an API process waiting for someone
else's server. Why, and the numbers: docs/adr/0010-check-deadline.md.

The places are locks of the request's own database session, so a request killed while
it waits frees its place with its connection.
"""

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from django.conf import settings
from django.db import connection

from core.errors import TooManyAttemptsError
from orgs.models import Organization
from orgs.tenancy import current_schema

log = logging.getLogger(__name__)

# First keys of pg_advisory_lock's two-key form.
ORGANIZATION_LOCK = 7_011_991  # with the organization's id
PROCESS_LOCK = 7_011_992  # with a place's number
RETRY_AFTER_S = 5
LIMIT = "checks_now_at_once"


@contextmanager
def place_for_a_check_now() -> Iterator[None]:
    """One per organization, and one API process always left for everything else;
    with no place free, TooManyAttemptsError. Never inside another one: a session is
    given a lock it already holds."""
    organization = Organization.objects.only("pk").get(schema_name=current_schema())
    places = range(max(1, settings.WEB_CONCURRENCY - 1))
    with (
        _one_of("organization", ORGANIZATION_LOCK, [organization.pk % 2**31]),
        _one_of("process", PROCESS_LOCK, places),
    ):
        yield


@contextmanager
def _one_of(place: str, lock: int, keys: Iterable[int]) -> Iterator[None]:
    for key in keys:
        if _asked("SELECT pg_try_advisory_lock(%s, %s)", lock, key):
            break
    else:
        log.info("check_now_refused", extra={"limit": LIMIT, "place": place})
        raise TooManyAttemptsError(RETRY_AFTER_S, limit=LIMIT)
    try:
        yield
    finally:
        _asked("SELECT pg_advisory_unlock(%s, %s)", lock, key)


def _asked(sql: str, lock: int, key: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(sql, [lock, key])
        row = cursor.fetchone()
    assert row is not None
    return bool(row[0])
