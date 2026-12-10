"""Counting requests per client.

The algorithm is a strategy: a Limiter is any function with fixed_window's first two
parameters and its return type, and core/throttling.py is handed one. Only the
fixed window exists. Why, and what the others would change: docs/adr/0016-rate-limiting.md
"""

import time
from collections.abc import Callable
from typing import NamedTuple

from django.core.cache import caches
from django.utils.connection import ConnectionProxy

WINDOW_S = 60
# Not the default cache, whose keys carry the organization's schema: one count per
# client across every organization it calls.
counters = ConnectionProxy(caches, "ratelimit")


class Decision(NamedTuple):
    allowed: bool
    retry_after: int  # seconds until a request will be allowed again


# (who is asking, how many they may make per minute) -> may this one go ahead?
Limiter = Callable[[str, int], Decision]


def fixed_window(key: str, limit: int, now: float | None = None) -> Decision:
    """One counter per client per clock minute; over `limit`, wait for the next minute.

    add() creates the counter with its expiry the first time and does nothing after;
    incr() ends in one INCRBY in Redis, so two requests arriving together cannot both
    read the same count. The counter outlives its minute by less than a minute.
    """
    window, elapsed = divmod(int(time.time() if now is None else now), WINDOW_S)
    counter = f"rl:{key}:{window}"
    counters.add(counter, 0, timeout=WINDOW_S)
    try:
        count: int = counters.incr(counter)
    except ValueError:
        # Expired since add(): Django's incr checks EXISTS before its INCRBY.
        counters.add(counter, 0, timeout=WINDOW_S)
        count = counters.incr(counter)
    if count == 1:
        # It may have expired between that EXISTS and the INCRBY, which made it
        # again with no expiry.
        counters.touch(counter, WINDOW_S)
    return Decision(allowed=count <= limit, retry_after=WINDOW_S - elapsed)


def peek(key: str, limit: int, now: float | None = None) -> Decision:
    """Whether one more fixed_window(key, limit) this minute would still be allowed,
    without counting it: for a limit on failures, checked before the attempt."""
    window, elapsed = divmod(int(time.time() if now is None else now), WINDOW_S)
    count: int = counters.get(f"rl:{key}:{window}", 0)
    return Decision(allowed=count < limit, retry_after=WINDOW_S - elapsed)


def give_back(key: str, now: float) -> None:
    """Take back one count of fixed_window(key, ..., now): for an attempt that, once
    made, turns out not to count. Nothing if its minute's counter is gone."""
    counter = f"rl:{key}:{int(now) // WINDOW_S}"
    try:
        left = counters.decr(counter)
    except ValueError:
        return
    if left < 0:
        # Expired between decr's EXISTS and its INCRBY, which made it again with no
        # expiry.
        counters.delete(counter)
