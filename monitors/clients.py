"""Pulse's long-lived network clients: one of each per process, built on first use.

Requests to URLs a customer gave, alerts included, use core.outbound.client instead.
Why shared, and why lazily: docs/adr/0001-shared-http-clients.md
"""

from functools import cache

import redis
from django.conf import settings


@cache
def redis_client() -> redis.Redis:
    """For locks. The cache goes through Django's cache framework instead."""
    return redis.Redis.from_url(settings.PULSE_REDIS_URL)
