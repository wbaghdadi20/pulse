"""Pulse's long-lived network clients: one of each per process, built on first use.

Requests to URLs a customer gave, alerts included, use core.outbound.client instead.
Why shared, and why lazily: docs/adr/0001-shared-http-clients.md
"""

from functools import cache

import redis
from django.conf import settings

from core import redis_guard


@cache
def redis_client() -> redis.Redis:
    """For locks. The cache goes through Django's cache framework instead."""
    return redis_guard.client(settings.PULSE_REDIS_URL)


@cache
def bounded_redis_client() -> redis.Redis:
    """For the record /ready/pipeline reads (monitors.progress), written by the tick
    and the worker's main process too: given up on, like a PING, after
    PULSE_DEPENDENCY_TIMEOUT_S, so a Redis that hangs never holds any of them."""
    timeout = settings.PULSE_DEPENDENCY_TIMEOUT_S
    return redis.Redis.from_pool(
        redis_guard.BoundedPool.from_url(
            settings.PULSE_REDIS_URL,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
        )
    )
