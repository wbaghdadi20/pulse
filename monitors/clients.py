"""Pulse's long-lived network clients: one of each per process, built on first use.

Requests to URLs a customer gave use core.outbound.client instead.
Why shared, and why lazily: docs/adr/0001-shared-http-clients.md
"""

from functools import cache

import httpx
import redis
from django.conf import settings


@cache
def webhook_client() -> httpx.Client:
    """For alerts. Connections to the receiver are reused."""
    return httpx.Client(timeout=settings.PULSE_WEBHOOK_TIMEOUT_S)


@cache
def redis_client() -> redis.Redis:
    """For locks. The cache goes through Django's cache framework instead."""
    return redis.Redis.from_url(settings.PULSE_REDIS_URL)
