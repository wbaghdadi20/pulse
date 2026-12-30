"""Redis given up on after half a second, then left alone for five: a Redis that
refuses, hangs or is slow never holds a request for longer. What each use of it does
instead: docs/adr/0067-without-redis.md.

One breaker per Redis server and process, shared by the caches and the API's
publishes: what one of them learns spares the others the wait.
"""

import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import redis
from django.core.cache.backends.redis import RedisCache, RedisCacheClient
from django.core.signals import request_finished, request_started
from django.dispatch import receiver
from kombu.exceptions import OperationalError
from kombu.transport.redis import Channel, Transport
from redis.connection import (
    AbstractConnection,
    Connection,
    ConnectionPool,
    SSLConnection,
)
from redis.utils import SENTINEL

log = logging.getLogger(__name__)

TIMEOUT_S = 0.5
PAUSE_S = 5.0
# The worst of 54,000 counts on a busy, healthy Redis took 19 ms (docs/adr/0067).
SLOW_ANSWER_S = 0.02
# To a socket, 0 means "do not wait".
LEAST_WAIT_S = 0.001
# Redis did not answer.
NO_ANSWER = (redis.ConnectionError, redis.TimeoutError, OperationalError)
# Redis answers, and takes no write: full, a replica, a snapshot or a copy to its
# replicas that failed, a user without the right.
_WRITES_REFUSED = (
    redis.OutOfMemoryError,
    redis.ReadOnlyError,
    redis.exceptions.NoPermissionError,
)
_WRITES_REFUSED_CODES = ("MISCONF", "NOREPLICAS")
# Written by whoever tries again: a read would be answered while writes are refused.
TRIAL_KEY = "redis_guard:trial"

clock: Callable[[], float] = time.monotonic


class RedisSkipped(redis.ConnectionError):
    """Not asked: it failed less than PAUSE_S ago, or this request has waited for it
    as long as it may."""


class _Allowance:
    """How long Redis may still be waited for."""

    def __init__(self) -> None:
        self.left_s = TIMEOUT_S
        self._slow_s = 0.0

    def spend(self, waited_s: float) -> None:
        self.left_s -= waited_s
        if waited_s > SLOW_ANSWER_S:
            self._slow_s += waited_s

    @property
    def spent(self) -> bool:
        return self.left_s <= LEAST_WAIT_S

    @property
    def spent_on_quick_answers(self) -> bool:
        """The caller asked for much, and Redis is well: nobody else has to skip it."""
        return self.spent and self._slow_s < TIMEOUT_S / 2


# The current request's, all its calls together; None outside a request.
_of_request: ContextVar[_Allowance | None] = ContextVar("redis_request", default=None)
# The current call's: its request's, else its own; None when no breaker guards it.
_of_call: ContextVar[_Allowance | None] = ContextVar("redis_call", default=None)


@receiver(request_started)
def _a_request_starts(**kwargs: Any) -> None:
    _of_request.set(_Allowance())


@receiver(request_finished)
def _a_request_ended(**kwargs: Any) -> None:
    _of_request.set(None)


@contextmanager
def _waiting(timeout_s: float) -> Iterator[float]:
    """Around one wait for Redis: how long it may take, at most `timeout_s`."""
    allowance = _of_call.get()
    if allowance is None:
        yield timeout_s
        return
    started = time.monotonic()
    try:
        yield max(min(timeout_s, allowance.left_s), LEAST_WAIT_S)
    finally:
        allowance.spend(time.monotonic() - started)


def _refuses_writes(exc: redis.RedisError) -> bool:
    return isinstance(exc, _WRITES_REFUSED) or str(exc).startswith(
        _WRITES_REFUSED_CODES
    )


class Breaker:
    def __init__(self, server: str) -> None:
        self.server = server
        self._lock = threading.Lock()
        self._opened_at: float | None = None
        self._next_try = 0.0

    @contextmanager
    def call(self) -> Iterator[bool]:
        """Around one call to Redis: RedisSkipped without making it while open, or
        for a request that has no wait left. One caller at a time tries again once the
        pause is over, and gets True: its call has to write."""
        allowance = _of_request.get() or _Allowance()
        if allowance.spent:
            raise RedisSkipped(f"this request has waited {TIMEOUT_S} s for Redis")
        trying = self._admit()
        token = _of_call.set(allowance)
        try:
            yield trying
        except NO_ANSWER as exc:
            if not allowance.spent_on_quick_answers:
                self._failed(exc)
            raise
        except redis.RedisError as exc:
            if _refuses_writes(exc):
                self._failed(exc)
            elif trying:
                self._answered()
            raise
        finally:
            _of_call.reset(token)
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


def find(host: str, port: int, timeout_s: float) -> list[str]:
    """The addresses of a name, in time. No timeout of a socket covers that, and the
    name of a stopped container goes with it: Docker then asks the host's DNS
    servers, for seconds. The thread left behind ends with its lookup."""
    found: list[str] = []
    failed: list[OSError] = []

    def look_up() -> None:
        try:
            for *_, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                found.append(str(address[0]))
        except OSError as exc:
            failed.append(exc)

    lookup = threading.Thread(target=look_up, daemon=True)
    lookup.start()
    lookup.join(timeout_s)
    if lookup.is_alive():
        raise TimeoutError(f"no address for {host} in {timeout_s:.1f} s")
    if failed:
        raise failed[0]
    return found


class _Bounded(Connection):
    @contextmanager
    def _connecting(self) -> Iterator[None]:
        timeout_s = self.socket_connect_timeout or TIMEOUT_S
        try:
            with _waiting(timeout_s) as self.socket_connect_timeout:
                yield
        finally:
            self.socket_connect_timeout = timeout_s

    def _connect(self) -> socket.socket:
        name = self.host
        with self._connecting():
            addresses = find(name, self.port, self.socket_connect_timeout or TIMEOUT_S)
        failed = OSError(f"no address for {name}")
        for address in addresses:
            # Connected to by address: redis-py would look the name up again, without
            # a bound.
            self.host = address
            try:
                with self._connecting():
                    connected: socket.socket = super()._connect()  # type: ignore[no-untyped-call]
                    return connected
            except OSError as exc:
                failed = exc
            finally:
                self.host = name
        raise failed

    def read_response(
        self, *args: Any, timeout: float | object = SENTINEL, **options: Any
    ) -> Any:
        if timeout is not SENTINEL:
            return super().read_response(*args, timeout=timeout, **options)
        with _waiting(self.socket_timeout or TIMEOUT_S) as at_most_s:
            return super().read_response(*args, timeout=at_most_s, **options)


class _BoundedSSL(SSLConnection, _Bounded):
    """In this order: once connected to the address, the certificate is checked
    against the name."""

    def _wrap_socket_with_ssl(self, sock: socket.socket) -> socket.socket:
        with self._connecting():
            wrapped: socket.socket = super()._wrap_socket_with_ssl(sock)  # type: ignore[no-untyped-call]
        return wrapped


_BOUNDED = {Connection: _Bounded, SSLConnection: _BoundedSSL}


class BoundedPool(ConnectionPool):
    """TIMEOUT_S to find Redis, to connect and for each answer, unless told
    otherwise; inside a breaker's call, for all of them together."""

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


class _BoundedChannel(Channel):
    connection_class = _Bounded
    connection_class_ssl = _BoundedSSL


class BoundedTransport(Transport):
    """Celery's, for the API's publishes."""

    Channel = _BoundedChannel


def client(url: str, timeout_s: float) -> redis.Redis:
    """Bounded, and never skipped: it asks whatever the breaker says."""
    return redis.Redis.from_pool(
        BoundedPool.from_url(
            url, socket_connect_timeout=timeout_s, socket_timeout=timeout_s
        )
    )


def ping(url: str, timeout_s: float) -> None:
    """Raises unless Redis answers now."""
    with client(url, timeout_s) as asked:
        asked.ping()


class GuardedRedis(redis.Redis):
    """Every command but a pipeline's goes through its server's breaker."""

    def execute_command(self, *args: Any, **options: Any) -> Any:
        server = self.connection_pool.connection_kwargs
        with breaker_of(
            server.get("host", "localhost"), server.get("port", 6379)
        ).call() as trying:
            if trying:
                super().execute_command("SET", TRIAL_KEY, 1, "EX", 1)  # type: ignore[no-untyped-call]
            return super().execute_command(*args, **options)  # type: ignore[no-untyped-call]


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
