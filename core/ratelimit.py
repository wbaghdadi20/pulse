"""Counting requests per client.

The algorithm is a strategy: a Limiter is any function with fixed_window's first two
parameters and its return type, and core/throttling.py is handed one. Only the
fixed window exists. Why, and what the others would change: docs/adr/0016-rate-limiting.md
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import NamedTuple

from django.core.cache import caches
from django.utils.connection import ConnectionProxy
from redis.exceptions import RedisError

from .errors import UnavailableError

WINDOW_S = 60
# Not the default cache, whose keys carry the organization's schema: one count per
# client across every organization it calls.
counters = ConnectionProxy(caches, "ratelimit")


class Decision(NamedTuple):
    allowed: bool
    retry_after: int  # seconds until a request will be allowed again


# (who is asking, how many they may make per minute) -> may this one go ahead?
Limiter = Callable[[str, int], Decision]


def fixed_window(
    key: str,
    limit: int,
    now: float | None = None,
    window_s: int = WINDOW_S,
    amount: int = 1,
) -> Decision:
    """One counter per client per clock window (a minute unless `window_s` says);
    over `limit`, wait for the next window. `amount` is what this one counts for.

    add() creates the counter with its expiry the first time and does nothing after;
    incr() ends in one INCRBY in Redis, so two requests arriving together cannot both
    read the same count. The counter outlives its window by less than a window.
    """
    window, elapsed = divmod(int(time.time() if now is None else now), window_s)
    counter = f"rl:{key}:{window}"
    counters.add(counter, 0, timeout=window_s)
    try:
        count: int = counters.incr(counter, amount)
    except ValueError:
        # Expired since add(): Django's incr checks EXISTS before its INCRBY.
        counters.add(counter, 0, timeout=window_s)
        count = counters.incr(counter, amount)
    if count == amount:
        # It may have expired between that EXISTS and the INCRBY, which made it
        # again with no expiry.
        counters.touch(counter, window_s)
    return Decision(allowed=count <= limit, retry_after=window_s - elapsed)


def peek(
    key: str, limit: int, now: float | None = None, window_s: int = WINDOW_S
) -> Decision:
    """Whether one more fixed_window(key, limit) in this window would still be allowed,
    without counting it: for a limit on failures, checked before the attempt."""
    window, elapsed = divmod(int(time.time() if now is None else now), window_s)
    count: int = counters.get(f"rl:{key}:{window}", 0)
    return Decision(allowed=count < limit, retry_after=window_s - elapsed)


def give_back(key: str, now: float, window_s: int = WINDOW_S) -> None:
    """Take back one count of fixed_window(key, ..., now, window_s): for an attempt
    that, once made, turns out not to count. Nothing if its window's counter is
    gone."""
    counter = f"rl:{key}:{int(now) // window_s}"
    try:
        left = counters.decr(counter)
    except ValueError:
        return
    if left < 0:
        # Expired between decr's EXISTS and its INCRBY, which made it again with no
        # expiry.
        counters.delete(counter)


@contextmanager
def fail_closed() -> Iterator[None]:
    """Redis failing inside it is a 503 with Retry-After, not a request let through
    uncounted nor a 500: for limits that must hold whenever the route answers."""
    try:
        yield
    except RedisError as exc:
        raise UnavailableError(
            "Rate limits cannot be counted right now; try again shortly.", 5
        ) from exc
