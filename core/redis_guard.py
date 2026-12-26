"""Redis given up on after half a second, then left alone for five: a Redis that
refuses or hangs never holds a request for longer. What each use of it does
instead: docs/adr/0067-without-redis.md.

One breaker per Redis server and process, shared by the caches, the locks and the
API's publishes: what one of them learns spares the others the wait.
"""

import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import redis
from django.core.cache.backends.redis import RedisCache, RedisCacheClient
from kombu.exceptions import OperationalError
from redis.connection import (
    AbstractConnection,
    Connection,
    ConnectionPool,
    SSLConnection,
)

log = logging.getLogger(__name__)

TIMEOUT_S = 0.5
PAUSE_S = 5.0
# Redis did not answer. Any other RedisError is an answer.
NO_ANSWER = (redis.ConnectionError, redis.TimeoutError, OperationalError)

clock: Callable[[], float] = time.monotonic


class RedisSkipped(redis.ConnectionError):
    """Not asked: it failed less than PAUSE_S ago."""


class Breaker:
    def __init__(self, server: str) -> None:
        self.server = server
        self._lock = threading.Lock()
        self._opened_at: float | None = None
        self._next_try = 0.0

    @contextmanager
    def call(self) -> Iterator[None]:
        """Around one call to Redis: RedisSkipped without making it while open. One
        caller at a time tries again once the pause is over."""
        trying = self._admit()
        try:
            yield
        except NO_ANSWER as exc:
            self._failed(exc)
            raise
        except redis.RedisError:
            if trying:
                self._answered()
            raise
        if trying:
            self._answered()

    def _admit(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return False
            now = clock()
            if now < self._next_try:
                raise RedisSkipped(f"{self.server} did not answer a moment ago")
            # The others keep skipping while this caller tries.
            self._next_try = now + PAUSE_S
            return True

    def _failed(self, exc: Exception) -> None:
        with self._lock:
            now = clock()
            opened, self._next_try = self._opened_at is None, now + PAUSE_S
            if opened:
                self._opened_at = now
        if opened:
            log.error(
                "redis_unavailable: %s, %s: %s; skipped for %d s at a time",
                self.server,
                type(exc).__name__,
                exc,
                PAUSE_S,
            )

    def _answered(self) -> None:
        with self._lock:
            opened_at, self._opened_at = self._opened_at, None
        if opened_at is not None:
            log.info(
                "redis_available: %s, after %d s", self.server, clock() - opened_at
            )


_breakers: dict[str, Breaker] = {}


def breaker_of(host: str, port: int) -> Breaker:
    server = f"{host}:{port}"
    return _breakers.setdefault(server, Breaker(server))


def server_of(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "localhost", parts.port or 6379


def find(host: str, port: int, timeout_s: float) -> None:
    """Whether the name resolves, in time. No timeout of a socket covers that, and
    the name of a stopped container goes with it: Docker then asks the host's DNS
    servers, for seconds. The thread left behind ends with its lookup."""
    failed: list[OSError] = []

    def look_up() -> None:
        try:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            failed.append(exc)

    lookup = threading.Thread(target=look_up, daemon=True)
    lookup.start()
    lookup.join(timeout_s)
    if lookup.is_alive():
        raise TimeoutError(f"no address for {host} in {timeout_s} s")
    if failed:
        raise failed[0]


class _FoundInTime(Connection):
    def _connect(self) -> socket.socket:
        find(self.host, self.port, self.socket_connect_timeout or TIMEOUT_S)
        connected: socket.socket = super()._connect()  # type: ignore[no-untyped-call]
        return connected


class _SSLFoundInTime(_FoundInTime, SSLConnection):
    pass


_BOUNDED = {Connection: _FoundInTime, SSLConnection: _SSLFoundInTime}


class BoundedPool(ConnectionPool):
    """TIMEOUT_S to find Redis, to connect and for each answer, unless told
    otherwise."""

    def __init__(
        self, connection_class: type[AbstractConnection] = Connection, **options: Any
    ) -> None:
        super().__init__(
            connection_class=_BOUNDED.get(connection_class, connection_class),
            **{
                "socket_connect_timeout": TIMEOUT_S,
                "socket_timeout": TIMEOUT_S,
                **options,
            },
        )


def ping(url: str, timeout_s: float) -> None:
    """Raises unless Redis answers now, whatever its breaker says."""
    pool = BoundedPool.from_url(
        url, socket_connect_timeout=timeout_s, socket_timeout=timeout_s
    )
    with redis.Redis.from_pool(pool) as client:
        client.ping()


class GuardedRedis(redis.Redis):
    """Every command but a pipeline's goes through its server's breaker."""

    def execute_command(self, *args: Any, **options: Any) -> Any:
        server = self.connection_pool.connection_kwargs
        with breaker_of(
            server.get("host", "localhost"), server.get("port", 6379)
        ).call():
            return super().execute_command(*args, **options)  # type: ignore[no-untyped-call]


def client(url: str) -> redis.Redis:
    return GuardedRedis.from_pool(BoundedPool.from_url(url))


class _CacheClient(RedisCacheClient):
    def __init__(self, servers: list[str], **options: Any) -> None:
        super().__init__(servers, pool_class=BoundedPool, **options)
        self._client = GuardedRedis


class GuardedRedisCache(RedisCache):
    def __init__(self, server: str, params: dict[str, Any]) -> None:
        super().__init__(server, params)
        self._class = _CacheClient


class Fallback:
    """What one use of Redis does instead while Redis fails: an ERROR line at the
    first time, an INFO line at the first success after, with how often and until
    when."""

    def __init__(self, instead: str) -> None:
        self.instead = instead
        self._lock = threading.Lock()
        self._times = 0
        self._last: datetime | None = None

    def used(self, exc: redis.RedisError) -> None:
        with self._lock:
            self._times += 1
            self._last = datetime.now(UTC)
            first = self._times == 1
        if first:
            log.error("without_redis: %s (%s)", self.instead, type(exc).__name__)

    def over(self) -> None:
        # Read without the lock: this runs after every success.
        if not self._times:
            return
        with self._lock:
            times, last = self._times, self._last
            self._times, self._last = 0, None
        if times and last is not None:
            log.info(
                "with_redis_again: until now %s, %d times, last at %s",
                self.instead,
                times,
                last.isoformat(timespec="seconds"),
            )
