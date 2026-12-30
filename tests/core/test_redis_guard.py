"""The breaker, against a real Redis taken away (tests/redis_valve.py)."""

import runpy
import socket
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import django.core.wsgi
import kombu.exceptions
import pytest
import redis
from django.core.cache import cache
from django.core.signals import request_finished, request_started
from redis._parsers import BaseParser

from config.celery import BATCH_SIZE, PulseApp
from core import redis_guard, startup
from core.redis_guard import PAUSE_S, TIMEOUT_S, Fallback, RedisSkipped
from monitors import clients

SLOWER_BY_AT_MOST_S = TIMEOUT_S + 0.1
# For an app's first message: making it took 0.3 s on a loaded machine.
LESS_THAN_TWO_WAITS_S = 2 * TIMEOUT_S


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


def test_a_lock_is_asked_for_while_the_cache_is_skipped(redis_valve):
    redis_valve.refuse()
    seconds(lambda: cache.get("a"))
    redis_valve.open()

    with pytest.raises(RedisSkipped):
        cache.get("a")
    assert clients.redis_client().set("a", 1)


def test_a_redis_that_hangs_under_an_open_connection_costs_the_timeout(redis_valve):
    cache.set("a", 1)
    redis_valve.hang()

    assert seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S


def test_a_tls_handshake_that_hangs_costs_the_timeout(redis_valve):
    client = redis_guard.client(
        redis_valve.url.replace("redis://", "rediss://"), TIMEOUT_S
    )
    redis_valve.hang()

    assert seconds(lambda: client.get("a")) < SLOWER_BY_AT_MOST_S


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


@pytest.mark.parametrize(
    "answer",
    [
        "OOM command not allowed when used memory > 'maxmemory'.",
        "MISCONF Redis is configured to save RDB snapshots, but it's currently unable "
        "to persist to disk.",
        "READONLY You can't write against a read only replica.",
        "NOREPLICAS Not enough good replicas to write.",
        "NOPERM User default has no permissions to run the 'set' command",
    ],
)
def test_every_way_to_refuse_writes_opens_the_breaker(guard_clock, answer):
    breaker = redis_guard.breaker_of("redis", 6379)

    with pytest.raises(redis.ResponseError), breaker.call():
        raise BaseParser.parse_error(answer)

    with pytest.raises(RedisSkipped), breaker.call():
        pass


def test_a_redis_that_refuses_writes_is_skipped_until_it_takes_one(
    redis_valve, guard_clock, caplog
):
    caplog.set_level("INFO")
    redis_valve.refuse_writes()
    assert cache.get("a") is None
    with pytest.raises(redis.ResponseError):
        cache.set("a", 1)
    with pytest.raises(RedisSkipped):
        cache.get("a")

    guard_clock(PAUSE_S)
    with pytest.raises(redis.ResponseError):
        cache.get("a")
    with pytest.raises(RedisSkipped):
        cache.get("a")

    redis_valve.take_writes()
    guard_clock(PAUSE_S)
    assert cache.get("a") is None
    assert lines(caplog) == ["redis_unavailable", "redis_available"]


def test_a_command_that_fits_no_value_is_an_answer(redis_valve):
    cache.set("a", "text")

    with pytest.raises(redis.ResponseError):
        cache.incr("a")

    assert cache.get("a") == "text"


# --- the half second of a request ---------------------------------------------------


@pytest.fixture
def in_a_request(db) -> Iterator[None]:
    request_started.send(sender=None)
    yield
    request_finished.send(sender=None)


def test_slow_answers_cost_a_request_the_timeout_in_all(
    redis_valve, in_a_request, caplog
):
    cache.set("a", 1)
    redis_valve.slow(0.2)

    assert [cache.get("a"), cache.get("a")] == [1, 1]
    assert seconds(lambda: cache.get("a")) < 0.2
    with pytest.raises(RedisSkipped):
        cache.get("a")
    assert lines(caplog) == ["redis_unavailable"]


def test_a_request_that_asked_for_too_much_ends_its_own_work_only(
    in_a_request, spend_the_half_second, caplog
):
    """Redis is well: whoever comes next is served."""
    cache.set("a", 1)

    spend_the_half_second()
    with pytest.raises(RedisSkipped):
        cache.get("a")

    request_started.send(sender=None)
    assert cache.get("a") == 1
    assert lines(caplog) == []


def test_after_many_quick_answers_a_redis_that_hangs_is_skipped_by_everyone(
    redis_valve, in_a_request
):
    for _ in range(20):
        cache.get("a")
    redis_valve.hang()

    assert seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S

    request_started.send(sender=None)
    with pytest.raises(RedisSkipped):
        cache.get("a")


def test_a_request_with_no_wait_left_leaves_the_next_try_to_another(
    redis_valve, in_a_request, spend_the_half_second, guard_clock
):
    cache.set("a", 1)
    spend_the_half_second()
    breaker = redis_guard.breaker_of("127.0.0.1", redis_valve.port)
    breaker._failed(redis.ConnectionError("down"))
    guard_clock(PAUSE_S)

    with pytest.raises(RedisSkipped):
        cache.get("a")

    request_started.send(sender=None)
    assert cache.get("a") == 1


def test_a_slow_new_connection_costs_the_timeout_in_all(redis_valve):
    """Its handshake alone has several answers."""
    redis_valve.slow(0.4)

    assert seconds(lambda: cache.get("a")) < SLOWER_BY_AT_MOST_S


@pytest.mark.django_db
def test_each_request_has_its_own_half_second(redis_valve):
    cache.set("a", 1)
    redis_valve.slow(0.2)

    for _ in range(3):
        request_started.send(sender=None)
        assert [cache.get("a"), cache.get("a")] == [1, 1]
        request_finished.send(sender=None)


def test_connections_a_restart_closed_are_replaced_without_an_outage(
    redis_valve, caplog
):
    client: Any = redis_guard.client(redis_valve.url, TIMEOUT_S)
    client.set("a", 1)
    redis_valve.refuse()
    redis_valve.open()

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
def api(redis_valve, monkeypatch) -> PulseApp:
    # Celery takes it over any broker it is given.
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    app = PulseApp("test", broker=redis_valve.url, set_as_current=False)
    app.conf.task_ignore_result = True
    app.bound_publishing()
    return app


@pytest.fixture
def publish(api) -> Callable[[], Any]:
    return lambda: api.send_task("a.task", queue="a-queue")


@pytest.fixture
def publish_together(api) -> Callable[[], None]:
    def publish() -> None:
        with api.batch() as together:
            for _ in range(api.batch_size):
                api.send_task("a.task", queue="a-queue", **together)

    return publish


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

    assert refused_in(publish) < LESS_THAN_TWO_WAITS_S
    assert refused_in(publish) < 0.05


def test_a_request_the_cache_has_kept_waiting_does_not_wait_again_to_publish(
    publish, redis_valve
):
    redis_valve.hang()
    seconds(lambda: cache.get("a"))

    assert refused_in(publish) < 0.05


@pytest.mark.usefixtures("in_a_request")
def test_a_batch_costs_one_answer(publish_together, publish, redis_valve, redis_db):
    publish()
    redis_valve.slow(0.1)

    publish_together()

    assert redis_db.llen("a-queue") == 1 + BATCH_SIZE


@pytest.mark.parametrize("outage", ["refuse", "hang", "refuse_writes"])
@pytest.mark.parametrize("connected", [True, False])
def test_a_batch_no_redis_takes_opens_the_breaker(
    publish_together, redis_valve, outage, connected
):
    if connected:
        publish_together()
    getattr(redis_valve, outage)()

    assert refused_in(publish_together) < LESS_THAN_TWO_WAITS_S
    assert refused_in(publish_together) < 0.05
    with pytest.raises(RedisSkipped):
        cache.get("a")


def test_a_batch_whose_caller_fails_sends_nothing(api, publish, redis_db):
    publish()

    with pytest.raises(LookupError), api.batch() as together:
        api.send_task("a.task", queue="a-queue", **together)
        raise LookupError

    assert redis_db.llen("a-queue") == 1


def test_a_worker_publishes_one_message_at_a_time(redis_valve, monkeypatch):
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    app = PulseApp("test", broker=redis_valve.url, set_as_current=False)

    assert app.batch_size == 1
    with app.batch() as together:
        assert together == {}


def test_a_publish_does_not_wait_for_a_slow_lookup(publish, slow_lookup):
    assert refused_in(publish) < LESS_THAN_TWO_WAITS_S
    assert refused_in(publish) < 0.05


@pytest.mark.usefixtures("in_a_request")
def test_a_slow_publish_costs_the_timeout_in_all(publish, redis_valve):
    redis_valve.slow(0.2)

    assert refused_in(publish) < LESS_THAN_TWO_WAITS_S


def test_a_publish_refused_as_a_write_opens_the_breaker(publish, redis_valve):
    publish()
    redis_valve.refuse_writes()
    refused_in(publish)

    with pytest.raises(RedisSkipped):
        cache.get("a")


def test_a_name_is_looked_up_once(redis_valve, settings, monkeypatch):
    """The second lookup would have no bound."""
    looked_up: list[str] = []
    real = socket.getaddrinfo

    def look_up(host: str, *args: Any, **kwargs: Any) -> Any:
        if host != "redis.test":
            return real(host, *args, **kwargs)
        looked_up.append(host)
        return real("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    url = redis_valve.url.replace("127.0.0.1", "redis.test")
    app = PulseApp("test", broker=url, set_as_current=False)
    app.conf.task_ignore_result = True
    app.bound_publishing()

    redis_guard.client(url, TIMEOUT_S).ping()
    assert looked_up == ["redis.test"]
    app.send_task("a.task", queue="a-queue")
    # kombu opens two connections.
    assert looked_up == ["redis.test"] * 3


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
    monkeypatch.setattr(django.core.wsgi, "get_wsgi_application", SimpleNamespace)
    monkeypatch.setattr(startup, "check_settings_at_start", lambda: None)
    monkeypatch.setattr(startup, "check_database_at_start", lambda: None)

    runpy.run_module("config.wsgi")

    assert bounded == [app]
    # This process imported config.celery alone, as a worker does.
    assert not app._bounded
    assert "socket_timeout" not in app.conf.broker_transport_options
