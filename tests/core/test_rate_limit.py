"""Rate limiting: the counting on its own, then through the API as 429 + Retry-After."""

import time
from typing import Any
from urllib.parse import urlsplit

import pytest
import redis
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache

from core import throttling
from core.errors import UnavailableError
from core.ratelimit import (
    WINDOW_S,
    Decision,
    _count,
    fail_closed,
    fixed_window,
    give_back,
    local_counters,
    or_in_process,
    peek,
)
from tests.conftest import client_for, membership_of

MINUTE = 1_800_000_000 // 60 * 60  # a timestamp exactly on a minute boundary
HOUR = 1_800_000_000 // 3600 * 3600

# --- the fixed window, with the clock passed in ------------------------------------


def test_requests_up_to_the_limit_are_allowed_and_the_next_is_not():
    answers = [fixed_window("alice", 3, now=MINUTE + 1).allowed for _ in range(5)]

    assert answers == [True, True, True, False, False]


def test_retry_after_is_the_time_left_in_the_minute():
    assert fixed_window("alice", 1, now=MINUTE).retry_after == 60
    assert fixed_window("alice", 1, now=MINUTE + 15).retry_after == 45
    assert fixed_window("alice", 1, now=MINUTE + 59.9).retry_after == 1


def test_the_count_starts_again_in_the_next_minute():
    for _ in range(4):
        fixed_window("alice", 3, now=MINUTE + 59)

    assert fixed_window("alice", 3, now=MINUTE + 60).allowed


def test_each_client_has_its_own_count():
    for _ in range(4):
        fixed_window("alice", 3, now=MINUTE)

    assert fixed_window("bob", 3, now=MINUTE).allowed


def test_a_fixed_window_lets_twice_the_limit_through_across_a_boundary():
    """The known weakness: documented in SECURITY.md, pinned here so it is no surprise."""
    end_of_minute = [
        fixed_window("alice", 3, now=MINUTE + 59).allowed for _ in range(3)
    ]
    start_of_next = [
        fixed_window("alice", 3, now=MINUTE + 60).allowed for _ in range(3)
    ]

    assert end_of_minute + start_of_next == [True] * 6


def test_peek_says_whether_one_more_would_pass_without_counting_it():
    assert peek("alice", 2, now=MINUTE) == Decision(allowed=True, retry_after=60)
    fixed_window("alice", 2, now=MINUTE)
    assert peek("alice", 2, now=MINUTE + 15) == Decision(allowed=True, retry_after=45)
    fixed_window("alice", 2, now=MINUTE)

    assert peek("alice", 2, now=MINUTE + 15) == Decision(allowed=False, retry_after=45)
    assert peek("alice", 2, now=MINUTE + 60).allowed
    assert peek("bob", 2, now=MINUTE).allowed


class RecordingCache:
    """Remembers the key and lifetime of every counter it is asked to create or
    give a lifetime."""

    def __init__(self) -> None:
        self.created: dict[str, int] = {}

    def add(self, key: str, value: int, timeout: int) -> None:
        self.created[key] = timeout

    def incr(self, key: str, amount: int) -> int:
        return 1

    def touch(self, key: str, timeout: int) -> None:
        self.created[key] = timeout


def test_the_counter_expires_instead_of_staying_in_the_cache_forever(monkeypatch):
    recording = RecordingCache()
    monkeypatch.setattr("core.ratelimit.counters", recording)

    fixed_window("alice", 3, now=MINUTE)

    assert recording.created == {f"rl:alice:{MINUTE // 60}": 60}


# --- against Redis ------------------------------------------------------------------
# Django's RedisCache.incr is EXISTS, then INCRBY: a counter can expire in between.


@pytest.fixture
def counters_in_redis(redis_db: redis.Redis, settings) -> redis.Redis:
    location = urlsplit(settings.PULSE_REDIS_URL)._replace(path="/15").geturl()
    settings.CACHES = {
        **settings.CACHES,
        "ratelimit": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": location,
        },
    }
    return redis_db


def counters_expire_right_after(monkeypatch, redis_db, owner: type, method: str):
    """Once: the counters vanish just after the next call of `method`."""
    real = getattr(owner, method)

    def then_expire(self: Any, *args: Any, **kwargs: Any) -> Any:
        answer = real(self, *args, **kwargs)
        monkeypatch.setattr(owner, method, real)
        for key in redis_db.keys("*rl:*"):
            redis_db.delete(key)
        return answer

    monkeypatch.setattr(owner, method, then_expire)


def the_counter(redis_db: redis.Redis) -> tuple[Any, int]:
    """Its count and its seconds left."""
    (key,) = redis_db.keys("*rl:*")
    return redis_db.get(key), redis_db.ttl(key)


def test_a_counter_that_expires_before_it_is_counted_counts_from_one(
    counters_in_redis, monkeypatch
):
    fixed_window("alice", 3, now=MINUTE)
    counters_expire_right_after(monkeypatch, counters_in_redis, RedisCache, "add")

    assert fixed_window("alice", 3, now=MINUTE + 59).allowed
    count, left = the_counter(counters_in_redis)
    assert count == b"1" and 0 < left <= 60


@pytest.mark.parametrize("amount", [1, 3])
def test_a_counter_that_expires_while_it_is_counted_still_expires(
    counters_in_redis, monkeypatch, amount
):
    fixed_window("alice", 3, now=MINUTE)
    counters_expire_right_after(monkeypatch, counters_in_redis, redis.Redis, "exists")

    assert fixed_window("alice", 3, now=MINUTE + 59, amount=amount).allowed
    count, left = the_counter(counters_in_redis)
    assert int(count) == amount and 0 < left <= 60


def test_giving_back_to_a_counter_that_expires_meanwhile_leaves_no_key(
    counters_in_redis, monkeypatch
):
    fixed_window("alice", 3, now=MINUTE)
    counters_expire_right_after(monkeypatch, counters_in_redis, redis.Redis, "exists")

    give_back("alice", MINUTE)

    assert counters_in_redis.keys("*rl:*") == []


# --- through the API ---------------------------------------------------------------

# Every request of a test lands in the same window (tests/conftest.py).
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("one_clock_minute")]
WRONG = {"email": "alice@example.com", "password": "not-the-password"}


def test_the_sixth_login_in_a_minute_is_a_429_with_retry_after(anon, settings):
    codes = [anon.post("/login", WRONG).status_code for _ in range(5)]
    blocked = anon.post("/login", WRONG)

    assert codes == [401] * settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE
    assert blocked.status_code == 429
    assert 1 <= int(blocked.headers["Retry-After"]) <= 60


def test_a_blocked_login_never_reaches_the_password_check(anon, monkeypatch):
    checked = []
    monkeypatch.setattr(
        "accounts.services.authenticate", lambda **kwargs: checked.append(kwargs)
    )

    for _ in range(8):
        anon.post("/login", WRONG)

    assert len(checked) == 5


def test_signup_shares_the_strict_limit_with_login(anon):
    for _ in range(5):
        anon.post("/login", WRONG)

    assert anon.post("/signup", WRONG).status_code == 429


def test_the_api_limit_is_the_configured_number_per_minute(api, settings):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 3

    codes = [api.get("/monitors/").status_code for _ in range(5)]

    assert codes == [200, 200, 200, 429, 429]


def test_the_login_limit_does_not_use_up_the_api_limit(api, anon):
    for _ in range(6):
        anon.post("/login", WRONG)

    assert api.get("/monitors/").status_code == 200


def test_another_address_has_its_own_count(user, settings):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 1
    here, elsewhere = client_for(user), client_for(user)

    assert here.get("/monitors/").status_code == 200
    assert here.get("/monitors/").status_code == 429
    assert elsewhere.get("/monitors/", REMOTE_ADDR="203.0.113.9").status_code == 200


def test_one_count_covers_every_organization_the_client_calls(user, globex, settings):
    """Per organization, a client in 100 of them would get 100 times the limit."""
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 2
    membership_of(user, globex)
    acme, other = client_for(user, "acme"), client_for(user, "globex")

    codes = [c.get("/monitors/").status_code for c in (acme, other, acme, other)]

    assert codes == [200, 200, 429, 429]


def test_a_made_up_forwarded_for_header_does_not_buy_a_new_count(anon):
    """X-Forwarded-For is whatever the client types. With no proxy configured it is ignored."""
    codes = [
        anon.post("/login", WRONG, HTTP_X_FORWARDED_FOR=f"198.51.100.{n}").status_code
        for n in range(6)
    ]

    assert codes == [401] * 5 + [429]


def test_behind_one_proxy_the_address_the_proxy_added_identifies_the_client(
    anon, settings
):
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}

    def login(real_client: str) -> int:
        # The client wrote "1.2.3.4"; the proxy appended the address it really saw.
        forwarded = f"1.2.3.4, {real_client}"
        response = anon.post("/login", WRONG, HTTP_X_FORWARDED_FOR=forwarded)
        return int(response.status_code)

    assert [login("198.51.100.7") for _ in range(6)] == [401] * 5 + [429]
    assert login("198.51.100.8") == 401


@pytest.mark.parametrize("path", ["/health", "/status"])
def test_health_and_status_are_never_rate_limited(anon, settings, path):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 1

    assert {anon.get(path).status_code for _ in range(10)} == {200}


# --- the strategy ------------------------------------------------------------------


def test_the_algorithm_can_be_swapped_without_touching_the_throttle(api, monkeypatch):
    """Any function with the Limiter signature works: here, one that refuses everyone."""

    def closed(key: str, limit: int) -> Decision:
        return Decision(allowed=False, retry_after=7)

    monkeypatch.setattr(throttling.RateLimitThrottle, "limiter", staticmethod(closed))

    response = api.get("/monitors/")

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"


def test_no_limit_on_guessing_is_ever_counted_in_a_process():
    """One that fell back as the general limit does would let each process allow it
    again while Redis is down."""
    throttles: list[type[throttling.RateLimitThrottle]] = [
        throttling.RateLimitThrottle,
        throttling.AuthRateThrottle,
        *throttling.AuthRateThrottle.__subclasses__(),
    ]

    assert {
        throttling.RateLimitThrottle: or_in_process,
        throttling.AuthRateThrottle: fixed_window,
        throttling.PasswordResetThrottle: fixed_window,
        throttling.MfaCodeThrottle: fixed_window,
    } == {throttle: throttle.limiter for throttle in throttles}


def test_the_processs_counters_are_bounded_and_keep_the_busiest(settings):
    settings.CACHES = {
        **settings.CACHES,
        "ratelimit-local": {
            **settings.CACHES["ratelimit-local"],
            "OPTIONS": {"MAX_ENTRIES": 300},
        },
    }

    for n in range(1000):
        _count(local_counters, "busy", 10, HOUR, WINDOW_S, 1)
        _count(local_counters, f"client-{n}", 10, HOUR, WINDOW_S, 1)

    store: Any = caches["ratelimit-local"]
    assert len(store._cache) <= 300
    assert not _count(local_counters, "busy", 10, HOUR, WINDOW_S, 1).allowed


# --- hourly windows, and counts that cannot be made ----------------------------------


def test_an_hourly_window_counts_in_clock_hours():
    answers = [
        fixed_window("reset", 3, now=HOUR + 60 * i, window_s=3600).allowed
        for i in range(4)
    ]

    assert answers == [True, True, True, False]
    assert fixed_window("reset", 3, now=HOUR + 1800, window_s=3600).retry_after == 1800
    assert fixed_window("reset", 3, now=HOUR + 3600, window_s=3600).allowed


def test_an_hourly_counter_is_kept_for_its_hour():
    fixed_window("reset", 3, now=HOUR, window_s=3600)
    store = caches["ratelimit"]
    key = store.make_key(f"rl:reset:{HOUR // 3600}")

    # LocMem's own expiry table: the only place it keeps a timeout.
    assert store._expire_info[key] > time.time() + 3500  # type: ignore[attr-defined]
    assert store.get(f"rl:reset:{HOUR // 3600}") == 1


def test_counts_that_cannot_be_made_fail_closed(settings):
    settings.CACHES = {
        **settings.CACHES,
        "ratelimit": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        },
    }
    with pytest.raises(UnavailableError) as raised, fail_closed():
        fixed_window("reset", 3)

    assert raised.value.retry_after == 5
    assert (
        str(raised.value)
        == "Rate limits cannot be counted right now; try again shortly."
    )


def test_fail_closed_lets_other_errors_through():
    with pytest.raises(KeyError), fail_closed():
        raise KeyError("not Redis")
