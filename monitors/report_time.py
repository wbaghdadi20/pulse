"""How long a report, or the monitor list's ?routed=, may keep an API process: a moment
in any of them, longer in one of the places that always leave one free. The numbers:
docs/adr/0065-reports-by-time.md, part 6."""

import time
from collections.abc import Callable
from contextlib import suppress

from django.db import connection
from redis.exceptions import RedisError

from core import ratelimit
from core.db import finished_within
from core.errors import UnavailableError
from orgs.tenancy import current_schema

from .at_once import place_for_a_long_report
from .errors import ReportTooSlow

FREE_S = 0.5  # in any process
# Of any process, for all the reports of an organization; then each takes a place.
FREE_WINDOW_S = 5
FREE_PER_WINDOW_MS = 1_000
DEADLINE_S = 20.0  # in a place


def bounded[T](
    compute: Callable[[], T], too_slow: Callable[[], UnavailableError] = ReportTooSlow
) -> T:
    """`compute` in one transaction; from its start again in a place when it was too
    long for any process. TooManyAttemptsError with no place free, `too_slow` past the
    deadline."""
    if _some_free_time_left():
        started = time.monotonic()
        try:
            with finished_within(connection, FREE_S):
                return compute()
        except TimeoutError:
            pass
        finally:
            _spend(time.monotonic() - started)
    with place_for_a_long_report():
        try:
            with finished_within(connection, DEADLINE_S):
                return compute()
        except TimeoutError as exc:
            raise too_slow() from exc


def _key() -> str:
    return f"reports:{current_schema()}"


def _some_free_time_left() -> bool:
    try:
        return ratelimit.peek(
            _key(), FREE_PER_WINDOW_MS, window_s=FREE_WINDOW_S
        ).allowed
    except RedisError:
        return False  # not counted, so not free: a place bounds it without Redis


def _spend(seconds: float) -> None:
    with suppress(RedisError):
        ratelimit.fixed_window(
            _key(),
            FREE_PER_WINDOW_MS,
            window_s=FREE_WINDOW_S,
            amount=round(1000 * seconds),
        )
