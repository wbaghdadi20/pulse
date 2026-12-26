"""The breaker, against a real Redis taken away (tests/redis_valve.py)."""

import runpy
import select
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

import django.core.wsgi
import kombu.exceptions
import pytest
import redis
from django.core.cache import cache

from config.celery import PulseApp
from core import redis_guard, startup
from core.redis_guard import PAUSE_S, TIMEOUT_S, Fallback, RedisSkipped
from monitors import clients

SLOWER_BY_AT_MOST_S = TIMEOUT_S + 0.1


def seconds(work: Callable[[], object]) -> float:
    started = time.perf_counter()
    with pytest.raises(redis.RedisError):
        work()
    return time.perf_counter() - started


def lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage().split(":")[0]
        for record in caplog.records
        if record.name == redis_guard.__name__
    ]


@pytest.mark.parametrize("outage", ["hang", "drop"])
def test_a_redis_that_does_not_answer_costs_the_timeout_once(redis_valve, outage):
    getattr(redis_valve, outage)()

    assert TIMEOUT_S <= seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S
    assert seconds(lambda: cache.get("a")) < 0.05
    assert seconds(lambda: clients.redis_client().get("a")) < 0.05


def test_a_redis_that_hangs_under_an_open_connection_costs_the_timeout(redis_valve):
    cache.set("a", 1)
    redis_valve.hang()

    assert seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S


@pytest.fixture
def slow_lookup(monkeypatch) -> None:
    """As Docker's DNS server is about the name of a container that is stopped."""
    real = socket.getaddrinfo

    def look_up(*args: Any, **kwargs: Any) -> Any:
        time.sleep(2)
        return real(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", look_up)


def test_a_name_that_is_slow_to_resolve_costs_the_timeout(redis_valve, slow_lookup):
    assert seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S
    assert seconds(lambda: clients.redis_client().get("a")) < 0.05


def test_a_name_that_does_not_resolve_is_no_answer(redis_valve, monkeypatch):
    def unknown(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)

    with pytest.raises(redis.ConnectionError, match="Name or service not known"):
        cache.get("a")


@pytest.mark.parametrize(
    ("scheme", "secure"), [("redis", False), ("rediss", True), ("unix", False)]
)
def test_each_kind_of_url_keeps_its_connection(scheme, secure):
    connection: Any = redis_guard.BoundedPool.from_url(
        f"{scheme}://redis/1"
    ).make_connection()

    assert isinstance(connection, redis.connection.SSLConnection) == secure
    assert connection.socket_timeout == TIMEOUT_S


def test_a_refused_connection_opens_the_breaker_and_one_success_closes_it(
    redis_valve, guard_clock, caplog
):
    caplog.set_level("INFO")
    cache.set("a", 1)
    redis_valve.refuse()
    with pytest.raises(redis.ConnectionError):
        cache.get("a")
    redis_valve.open()

    with pytest.raises(RedisSkipped):
        cache.get("a")
    guard_clock(PAUSE_S)

    assert cache.get("a") == 1
    assert cache.get("a") == 1
    assert lines(caplog) == ["redis_unavailable", "redis_available"]


def test_a_trial_that_fails_waits_for_another_pause_without_another_line(
    redis_valve, guard_clock, caplog
):
    redis_valve.refuse()
    seconds(lambda: cache.get("a"))
    guard_clock(PAUSE_S)
    seconds(lambda: cache.get("a"))

    with pytest.raises(RedisSkipped):
        cache.get("a")
    assert lines(caplog) == ["redis_unavailable"]


def test_one_caller_tries_again_while_the_others_skip(guard_clock):
    breaker = redis_guard.breaker_of("redis", 6379)
    with pytest.raises(redis.ConnectionError), breaker.call():
        raise redis.ConnectionError
    guard_clock(PAUSE_S)

    with breaker.call():
        skipped: list[bool] = []

        def another() -> None:
            try:
                with breaker.call():
                    skipped.append(False)
            except RedisSkipped:
                skipped.append(True)

        other = threading.Thread(target=another)
        other.start()
        other.join()

    assert skipped == [True]
    with breaker.call():
        pass


def test_a_refused_command_is_an_answer(redis_valve):
    """Out of memory, a wrong type: Redis is there, and the next command is sent."""
    client = clients.redis_client()
    client.set("a", "text")

    with pytest.raises(redis.ResponseError):
        client.incr("a")

    assert client.get("a") == b"text"


def test_connections_a_restart_closed_are_replaced_without_an_outage(
    redis_valve, caplog
):
    client: Any = clients.redis_client()
    client.set("a", 1)
    kept = client.connection_pool._available_connections[0]._sock
    redis_valve.refuse()
    redis_valve.open()
    # The packet that closes it can be lost, and is sent again after 200 ms.
    assert select.select([kept], [], [], 5)[0]

    assert client.get("a") == b"1"
    assert lines(caplog) == []


def test_a_fallback_logs_its_first_and_last_use(caplog):
    caplog.set_level("INFO")
    fallback = Fallback("pages are made by hand")
    fallback.over()
    fallback.used(redis.ConnectionError("down"))
    fallback.used(redis.ConnectionError("down"))
    fallback.over()
    fallback.over()

    first, last = (r for r in caplog.records if r.name == redis_guard.__name__)
    assert (first.levelname, first.getMessage()) == (
        "ERROR",
        "without_redis: pages are made by hand (ConnectionError)",
    )
    assert last.levelname == "INFO"
    assert last.getMessage().startswith(
        "with_redis_again: until now pages are made by hand, 2 times, last at 20"
    )


# --- publishing from a request ------------------------------------------------------


@pytest.fixture
def publish(redis_valve, monkeypatch) -> Callable[[], Any]:
    # Celery takes it over any broker it is given.
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    app = PulseApp("test", broker=f"redis://127.0.0.1:{redis_valve.port}/15")
    app.conf.task_ignore_result = True
    app.bound_publishing()
    return lambda: app.send_task("a.task", queue="a-queue")


def refused_in(publish: Callable[[], Any]) -> float:
    started = time.perf_counter()
    with pytest.raises(kombu.exceptions.OperationalError):
        publish()
    return time.perf_counter() - started


@pytest.mark.parametrize("outage", ["hang", "drop"])
@pytest.mark.parametrize("connected", [True, False])
def test_a_publish_no_redis_takes_fails_after_the_timeout_then_at_once(
    publish, redis_valve, outage, connected
):
    if connected:
        publish()
    getattr(redis_valve, outage)()

    assert refused_in(publish) < SLOWER_BY_AT_MOST_S
    assert refused_in(publish) < 0.05


def test_a_request_the_cache_has_kept_waiting_does_not_wait_again_to_publish(
    publish, redis_valve
):
    redis_valve.hang()
    seconds(lambda: cache.get("a"))

    assert refused_in(publish) < 0.05


def test_a_publish_does_not_wait_for_a_slow_lookup(publish, slow_lookup):
    assert refused_in(publish) < SLOWER_BY_AT_MOST_S
    assert refused_in(publish) < 0.05


def test_publishing_works_again_after_the_outage(
    publish, redis_valve, guard_clock, redis_db
):
    publish()
    redis_valve.refuse()
    refused_in(publish)
    redis_valve.open()
    guard_clock(PAUSE_S)

    publish()

    assert redis_db.llen("a-queue") == 2


def test_the_apis_processes_bound_their_publishes_and_a_workers_do_not(monkeypatch):
    from config.celery import app

    bounded: list[PulseApp] = []
    monkeypatch.setattr(PulseApp, "bound_publishing", lambda self: bounded.append(self))
    monkeypatch.setattr(django.core.wsgi, "get_wsgi_application", lambda: None)
    monkeypatch.setattr(startup, "check_settings_at_start", lambda: None)
    monkeypatch.setattr(startup, "check_database_at_start", lambda: None)

    runpy.run_module("config.wsgi")

    assert bounded == [app]
    # This process imported config.celery alone, as a worker does.
    assert not app._bounded
    assert "socket_timeout" not in app.conf.broker_transport_options
