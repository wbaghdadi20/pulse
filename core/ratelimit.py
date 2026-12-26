"""Counting requests per client.

The algorithm is a strategy: a Limiter is any function with fixed_window's first two
parameters and its return type, and core/throttling.py is handed one. Only the
fixed window exists. Why, and what the others would change: docs/adr/0016-rate-limiting.md
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple

from django.core.cache import caches
from django.core.cache.backends.base import BaseCache
from django.utils.connection import ConnectionProxy
from redis.exceptions import RedisError

from .errors import UnavailableError
from .redis_guard import Fallback

WINDOW_S = 60
# Not the default cache, whose keys carry the organization's schema: one count per
# client across every organization it calls.
counters = ConnectionProxy(caches, "ratelimit")
# This process's own, for the limits that may be approximate while Redis fails.
local_counters = ConnectionProxy(caches, "ratelimit-local")
counted_here = Fallback("rate limits are counted in each process")
refused = Fallback("requests whose limit must hold are refused with 503")


class Decision(NamedTuple):
    allowed: bool
    retry_after: int  # seconds until a request will be allowed again


# (who is asking, how many they may make per minute) -> may this one go ahead?
Limiter = Callable[[str, int], Decision]


def fixed_window(
    key: str, limit: int, now: float | None = None, window_s: int = WINDOW_S
) -> Decision:
    """One counter per client per clock window (a minute unless `window_s` says);
    over `limit`, wait for the next window.

    add() creates the counter with its expiry the first time and does nothing after;
    incr() ends in one INCRBY in Redis, so two requests arriving together cannot both
    read the same count. The counter outlives its window by less than a window.
    RedisError when it cannot count: the caller refuses (fail_closed) or counts
    in the process (or_in_process).
    """
    return _count(counters, key, limit, now, window_s)


def or_in_process(key: str, limit: int, now: float | None = None) -> Decision:
    """fixed_window, counted in this process while Redis fails: the limit then holds
    per process. Never for a limit on guessing a password or a code
    (docs/adr/0067)."""
    try:
        decision = fixed_window(key, limit, now)
    except RedisError as exc:
        counted_here.used(exc)
        return _count(local_counters, key, limit, now, WINDOW_S)
    counted_here.over()
    return decision


def _count(
    store: BaseCache | ConnectionProxy[Any],
    key: str,
    limit: int,
    now: float | None,
    window_s: int,
) -> Decision:
    window, elapsed = divmod(int(time.time() if now is None else now), window_s)
    counter = f"rl:{key}:{window}"
    store.add(counter, 0, timeout=window_s)
    try:
        count: int = store.incr(counter)
    except ValueError:
        # Expired since add(): Django's incr checks EXISTS before its INCRBY.
        store.add(counter, 0, timeout=window_s)
        count = store.incr(counter)
    if count == 1:
        # It may have expired between that EXISTS and the INCRBY, which made it
        # again with no expiry.
        store.touch(counter, window_s)
    return Decision(allowed=count <= limit, retry_after=window_s - elapsed)


def peek(key: str, limit: int, now: float | None = None) -> Decision:
    """Whether one more fixed_window(key, limit) this minute would still be allowed,
    without counting it: for a limit on failures, checked before the attempt. Read
    where or_in_process counts."""
    window, elapsed = divmod(int(time.time() if now is None else now), WINDOW_S)
    counter = f"rl:{key}:{window}"
    count: int
    try:
        count = counters.get(counter, 0)
    except RedisError as exc:
        counted_here.used(exc)
        count = local_counters.get(counter, 0)
    return Decision(allowed=count < limit, retry_after=WINDOW_S - elapsed)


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
        refused.used(exc)
        raise UnavailableError(
            "Rate limits cannot be counted right now; try again shortly.", 5
        ) from exc
    refused.over()
