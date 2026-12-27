"""Places for the requests that keep an API process for long: they wait for someone
else's server, or for a large report.

A place is a lock of the request's own database session, so a request killed while it
waits frees its place with its connection. The numbers: docs/adr/0010-check-deadline.md.
"""

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.conf import settings
from django.db import connection

from .errors import TooManyAttemptsError

log = logging.getLogger(__name__)

# First key of pg_advisory_lock's two-key form; the second is a place's number.
PROCESS_LOCK = 7_011_992
RETRY_AFTER_S = 5


@dataclass(frozen=True)
class Waits:
    """A kind of request that keeps a process: its 429's `limit`, the log line of one,
    and whether, where there are several places, it leaves one to the other kinds."""

    limit: str
    refused: str
    leaves_one: bool = False


@contextmanager
def process_place(waits: Waits) -> Iterator[None]:
    """One of the API's processes, one always left for everything else. With none
    free, TooManyAttemptsError."""
    places = range(max(1, settings.WEB_CONCURRENCY - 1))
    if waits.leaves_one:
        places = places[1:] or places
    with one_of("process", PROCESS_LOCK, places, waits):
        yield


@contextmanager
def one_of(place: str, lock: int, keys: Iterable[int], waits: Waits) -> Iterator[None]:
    """Never inside another one with the same lock: a session is given a lock it
    already holds."""
    for key in keys:
        if _asked("SELECT pg_try_advisory_lock(%s, %s)", lock, key):
            break
    else:
        log.info(waits.refused, extra={"limit": waits.limit, "place": place})
        raise TooManyAttemptsError(RETRY_AFTER_S, limit=waits.limit)
    try:
        yield
    finally:
        _asked("SELECT pg_advisory_unlock(%s, %s)", lock, key)


@contextmanager
def held_if_free(lock: int, key: int) -> Iterator[bool]:
    """Whether the block holds the lock: False while another session does."""
    held = _asked("SELECT pg_try_advisory_lock(%s, %s)", lock, key)
    try:
        yield held
    finally:
        if held:
            _asked("SELECT pg_advisory_unlock(%s, %s)", lock, key)


def _asked(sql: str, lock: int, key: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(sql, [lock, key])
        row = cursor.fetchone()
    assert row is not None
    return bool(row[0])
