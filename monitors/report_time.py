"""How long a report, or a build of the status page, may keep an API process: a moment
in any of them, longer in one of the places that always leave one free. The numbers:
docs/adr/0065-reports-by-time.md, part 6."""

import time
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress

from django.db import connection
from redis.exceptions import RedisError

from core import ratelimit
from core.db import finished_within
from orgs.tenancy import current_schema

from .at_once import place_for_a_long_report
from .errors import ReportTooSlow

FREE_S = 0.5  # in any process
# Of any process, for all of an organization's reports, and as much for the builds of
# its page; then each takes a place.
FREE_WINDOW_S = 5
FREE_PER_WINDOW_MS = 1_000
DEADLINE_S = 20.0  # in a place


def bounded[T](compute: Callable[[], T]) -> T:
    """A report. TooManyAttemptsError with no place free, ReportTooSlow past the
    deadline."""
    try:
        return computed(compute, budget="reports", place=place_for_a_long_report)
    except TimeoutError as exc:
        raise ReportTooSlow from exc


def computed[T](
    compute: Callable[[], T],
    *,
    budget: str,
    place: Callable[[], AbstractContextManager[None]],
    counted: bool = True,
) -> T:
    """`compute` in one transaction; from its start again in a `place` when it was too
    long for any process, or the organization has spent `budget`'s free time, or that
    cannot be `counted`. TimeoutError past the deadline."""
    if counted and _some_free_time_left(budget):
        started = time.monotonic()
        try:
            with finished_within(connection, FREE_S):
                return compute()
        except TimeoutError:
            pass
        finally:
            _spend(budget, time.monotonic() - started)
    with place(), finished_within(connection, DEADLINE_S):
        return compute()


def _key(budget: str) -> str:
    return f"{budget}:{current_schema()}"


def _some_free_time_left(budget: str) -> bool:
    try:
        return ratelimit.peek(
            _key(budget), FREE_PER_WINDOW_MS, window_s=FREE_WINDOW_S
        ).allowed
    except RedisError:
        return False  # not counted, so not free: a place bounds it without Redis


def _spend(budget: str, seconds: float) -> None:
    with suppress(RedisError):
        ratelimit.fixed_window(
            _key(budget),
            FREE_PER_WINDOW_MS,
            window_s=FREE_WINDOW_S,
            amount=round(1000 * seconds),
        )
