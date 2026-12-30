"""The API while Redis is away, hangs, and is back (docs/adr/0067), against a real
Redis taken away (tests/redis_valve.py)."""

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import kombu.exceptions
import psycopg
import pytest
import redis
from django.contrib.auth import authenticate
from django.core.cache import caches
from django.core.cache.backends import base, locmem
from django.db import connection
from django.utils import timezone

from accounts import services as accounts
from accounts.models import AccountEvent, User
from accounts.tasks import send_password_reset
from apikeys import keys
from apikeys import services as apikeys
from core import places, throttling
from core.redis_guard import PAUSE_S, TIMEOUT_S
from monitors import clients, services, status_page, tasks
from monitors.models import Incident, Monitor
from orgs.limits import limits_of
from tests.conftest import (
    MONITOR_PAYLOAD,
    TenantClient,
    client_with_key,
    create_api_key,
    create_monitor,
    mark_deleted,
    mark_restored,
    membership_of,
    token_for,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("one_clock_minute")]

EMAIL = "alice@example.com"
PASSWORD = "correct horse battery staple"
CANNOT_COUNT = {"detail": "Rate limits cannot be counted right now; try again shortly."}


@pytest.fixture(params=["refuse", "hang", "refuse_writes"])
def outage(request, redis_valve) -> None:
    getattr(redis_valve, request.param)()


@pytest.fixture
def alice(db) -> User:
    alice: User = User.objects.create_user(EMAIL, PASSWORD)
    membership_of(alice)
    return alice


@pytest.fixture
def monitor(db) -> Monitor:
    return create_monitor(is_public=True)


def log_in(password: str = PASSWORD) -> Any:
    return TenantClient().post(
        "/login", {"email": EMAIL, "password": password}, format="json"
    )


def seconds(work: Callable[[], object]) -> float:
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


def logged(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


# --- what still answers -------------------------------------------------------------


def test_reads_answer(outage, api, anon, monitor):
    assert api.get("/monitors/").status_code == 200
    assert anon.get("/status").status_code == 200
    assert anon.get("/status/live").status_code == 200


def test_ready_names_redis(redis_valve, anon):
    redis_valve.refuse()

    response = anon.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "ok", "redis": "failed"}


def test_a_refresh_and_a_logout_answer(redis_valve, alice):
    session = log_in().json()
    redis_valve.refuse()

    refreshed = TenantClient().post(
        "/token/refresh", {"refresh_token": session["refresh_token"]}, format="json"
    )
    assert refreshed.status_code == 200
    me = TenantClient()
    me.credentials(HTTP_AUTHORIZATION=f"Bearer {refreshed.json()['access_token']}")
    assert me.post("/logout").status_code == 204


def test_the_first_request_waits_for_the_timeout_and_the_next_does_not(
    redis_valve, api, monitor
):
    api.get("/monitors/")
    usual = min(seconds(lambda: api.get("/monitors/")) for _ in range(3))
    redis_valve.hang()

    first = seconds(lambda: api.get("/monitors/"))
    second = seconds(lambda: api.get("/monitors/"))

    assert first < usual + TIMEOUT_S + 0.1
    assert second < usual + 0.1


def test_a_slow_redis_costs_a_request_the_timeout_in_all(redis_valve, alice):
    """A login asks Redis about ten times."""
    log_in()
    usual = min(seconds(log_in) for _ in range(2))
    redis_valve.slow(0.3)

    assert seconds(log_in) < usual + TIMEOUT_S + 0.1


@pytest.mark.after_commit_may_fail
def test_check_now_answers_with_the_result(
    outage, api, monitor, fake_check, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(f"/monitors/{monitor.pk}/check/")

    assert response.status_code == 200


# --- the limits that must hold ------------------------------------------------------


def test_a_login_is_refused_before_the_password_is_looked_at(outage, alice, caplog):
    for password in (PASSWORD, "a guess"):
        response = log_in(password)
        assert (response.status_code, response.json()) == (503, CANNOT_COUNT)
        assert response["Retry-After"] == "5"

    assert not AccountEvent.objects.filter(user=alice).exists()
    assert len(logged(caplog, "without_redis: requests whose limit must hold")) == 1


def test_signup_and_the_password_check_are_refused(outage, alice, open_signup):
    signup = TenantClient().post(
        "/signup",
        {
            "email": "new@example.com",
            "password": PASSWORD,
            "organization_name": "Initech",
            "slug": "initech",
        },
        format="json",
    )
    me = TenantClient()
    me.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(alice)}")
    reauth = me.post("/reauth", {"password": PASSWORD}, format="json")

    assert [(r.status_code, r["Retry-After"]) for r in (signup, reauth)] == [
        (503, "5"),
        (503, "5"),
    ]
    assert not User.objects.filter(email="new@example.com").exists()


def test_a_password_is_never_checked_once_its_own_count_fails(
    redis_valve, alice, monkeypatch
):
    """Redis goes between the address's count and the email's."""
    real = throttling.AuthRateThrottle.allow_request

    def then_down(self, request, view) -> bool:
        allowed = real(self, request, view)
        redis_valve.refuse()
        return allowed

    monkeypatch.setattr(throttling.AuthRateThrottle, "allow_request", then_down)

    assert log_in().status_code == 503
    assert not AccountEvent.objects.filter(user=alice).exists()


def test_a_login_whose_count_cannot_be_given_back_succeeds(
    redis_valve, alice, monkeypatch, caplog
):
    """Redis goes while the password is checked."""
    real = authenticate

    def then_down(*args: Any, **kwargs: Any) -> Any:
        user = real(*args, **kwargs)
        redis_valve.refuse()
        return user

    monkeypatch.setattr(accounts, "authenticate", then_down)

    assert log_in().status_code == 200
    assert logged(caplog, "a right password's count not given back")


def test_logins_work_again_once_redis_is_back(redis_valve, guard_clock, alice, caplog):
    caplog.set_level("INFO")
    redis_valve.refuse()
    assert log_in().status_code == 503
    redis_valve.open()
    guard_clock(PAUSE_S)

    assert log_in().status_code == 200
    assert len(logged(caplog, "with_redis_again: until now requests whose")) == 1


def test_one_request_that_asks_redis_for_much_keeps_nobody_from_logging_in(
    spend_the_half_second, alice
):
    spend_the_half_second()

    assert log_in().status_code == 200


# --- the limits counted in the process ----------------------------------------------


def test_the_general_limit_still_refuses(outage, api, settings, caplog):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 3

    codes = [api.get("/monitors/").status_code for _ in range(4)]

    assert codes == [200, 200, 200, 429]
    assert len(logged(caplog, "without_redis: rate limits are counted")) == 1


def test_an_api_keys_limit_and_wrong_keys_still_refuse(
    outage, monitor, settings, monkeypatch
):
    settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE = 2
    _, secret = create_api_key("member")
    limits = limits_of

    def of_two(organization: Any) -> Any:
        return replace(limits(organization), api_key_requests_per_minute=2)

    monkeypatch.setattr(apikeys, "limits_of", of_two)
    mine = client_with_key(secret)
    assert [mine.get("/monitors/").status_code for _ in range(3)] == [200, 200, 429]

    wrong = client_with_key(keys.generate())
    assert [wrong.get("/monitors/").status_code for _ in range(3)] == [401, 401, 429]


def test_wrong_keys_are_refused_in_a_redis_that_takes_no_write(
    redis_valve, monitor, settings, caplog
):
    """Its reads say that nobody has failed yet."""
    settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE = 10
    redis_valve.refuse_writes()
    wrong = client_with_key(keys.generate())

    codes = [wrong.get("/monitors/").status_code for _ in range(40)]

    assert codes == [401] * 10 + [429] * 30
    assert len(logged(caplog, "without_redis: rate limits are counted")) == 1


# --- what may keep an API process ----------------------------------------------------


def test_a_url_is_refused_before_its_name_is_looked_up(outage, api, dns, caplog):
    """The time of lookups is counted in Redis alone (docs/adr/0015)."""
    body = {**MONITOR_PAYLOAD, "url": "https://shop.example.com/"}

    for _ in range(3):
        response = api.post("/monitors/", body, format="json")
        assert (response.status_code, response.json()) == (503, CANNOT_COUNT)
        assert response["Retry-After"] == "5"

    assert dns.lookups == []
    assert not Monitor.objects.exists()
    assert not logged(caplog, "with_redis_again: until now requests whose")


def test_every_report_takes_a_place(outage, api, monitor, settings):
    """None is free: what they took of the 1 s in each 5 is not counted
    (docs/adr/0065)."""
    settings.WEB_CONCURRENCY = 2
    assert api.get("/reliability/").status_code == 200

    params = connection.get_connection_params()
    with psycopg.connect(**params, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s, 0)", [places.PROCESS_LOCK])
        response = api.get("/reliability/")

    assert response.status_code == 429
    assert response.json()["limit"] == "long_reports_at_once"


# --- the status page ----------------------------------------------------------------


def names(client: TenantClient) -> list[str]:
    return [m["name"] for m in client.get("/status").json()["monitors"]]


def test_the_page_is_built_once_in_five_seconds_and_logged_once(
    outage, anon, monitor, monkeypatch, caplog
):
    built = []
    real = status_page.build_status_page

    def counted() -> dict[str, Any]:
        built.append(1)
        return real()

    monkeypatch.setattr(status_page, "build_status_page", counted)

    for _ in range(10):
        anon.get("/status")

    assert len(built) == 1
    assert len(logged(caplog, "without_redis: status pages")) == 1


@pytest.fixture
def copies_clock(monkeypatch) -> Callable[[float], None]:
    """The time the process's copies read, as Django's in-process cache does."""
    passed = [0.0]

    class Time:
        time = staticmethod(lambda: time.time() + passed[0])

    monkeypatch.setattr(locmem, "time", Time)
    monkeypatch.setattr(base, "time", Time)

    def wait(s: float) -> None:
        passed[0] += s

    return wait


def test_an_incident_opened_by_another_process_shows_once_the_copy_expires(
    outage, anon, monitor, copies_clock
):
    def states() -> list[str]:
        return [m["state"] for m in anon.get("/status").json()["monitors"]]

    before = states()
    # What another process commits reaches this one's database, not its copy.
    Incident.objects.create(monitor=monitor, cause="down")
    copies_clock(4)
    assert states() == before
    copies_clock(1.1)

    assert states() == ["down"] != before


@pytest.mark.after_commit_may_fail
def test_a_change_in_this_process_shows_at_once(
    outage, api, anon, monitor, django_capture_on_commit_callbacks
):
    assert names(anon) == [monitor.name]

    with django_capture_on_commit_callbacks(execute=True):
        api.patch(f"/monitors/{monitor.pk}/", {"is_public": False}, format="json")

    assert names(anon) == []


def test_one_organizations_copy_is_never_anothers(outage, anon, monitor, globex):
    with globex:
        create_monitor(contact=None, name="theirs", is_public=True)

    assert names(anon) == [monitor.name]
    assert [
        m["name"] for m in TenantClient(slug="globex").get("/status").json()["monitors"]
    ] == ["theirs"]


@pytest.mark.after_commit_may_fail
def test_a_deleted_organizations_page_is_gone_and_a_restored_ones_is_back(
    outage, anon, monitor, acme, django_capture_on_commit_callbacks
):
    assert anon.get("/status").status_code == 200
    mark_deleted(acme)
    with django_capture_on_commit_callbacks(execute=True):
        status_page.forget_for_deletion()
    assert anon.get("/status").status_code == 404
    mark_restored(acme)
    with django_capture_on_commit_callbacks(execute=True):
        status_page.invalidate()

    assert anon.get("/status").status_code == 200


def test_a_cache_turned_off_keeps_no_copy(outage, anon, monitor, settings):
    settings.PULSE_STATUS_CACHE_SECONDS = 0
    assert names(anon) == [monitor.name]
    Monitor.objects.filter(pk=monitor.pk).update(name="renamed")

    assert names(anon) == ["renamed"]


def test_with_redis_the_process_keeps_no_copy(redis_valve, anon, monitor):
    anon.get("/status")

    assert caches["status-local"].get(status_page.cache_key()) is None
    assert caches["default"].get(status_page.cache_key()) is not None


# --- the locks ----------------------------------------------------------------------


def test_a_check_without_its_lock_fails_and_checks_nothing(outage, monitor, fake_check):
    with pytest.raises(redis.RedisError):
        tasks.run_check(monitor.pk)

    assert fake_check.calls == []


def test_a_redis_that_stops_for_a_second_costs_no_check(
    redis_valve, redis_db, monitor, fake_check
):
    """Given up on, the lock would still be taken once Redis goes on, by nobody."""
    clients.redis_client().ping()

    with redis_valve.paused(1):
        tasks.run_check(monitor.pk)

    assert fake_check.calls == [monitor]
    assert not redis_db.exists(tasks.lock_key(monitor.pk))


def test_a_lock_that_cannot_be_released_does_not_fail_the_check(
    redis_valve, monitor, monkeypatch, caplog
):
    checked = []

    def then_down(monitor_id: int) -> None:
        checked.append(monitor_id)
        redis_valve.refuse()

    monkeypatch.setattr(tasks, "_check", then_down)

    tasks.run_check(monitor.pk)

    assert checked == [monitor.pk]
    assert logged(caplog, f"monitor {monitor.pk}: the lock was not released")


def test_a_lock_is_released_when_redis_failed_only_during_the_check(
    redis_valve, redis_db, monitor, monkeypatch
):
    """Kept, it would stop the monitor's checks for as long as it lives."""

    def with_a_hiccup(monitor_id: int) -> None:
        redis_valve.refuse()
        with pytest.raises(redis.ConnectionError):
            caches["default"].get("a")
        redis_valve.open()

    monkeypatch.setattr(tasks, "_check", with_a_hiccup)

    tasks.run_check(monitor.pk)

    assert not redis_db.exists(tasks.lock_key(monitor.pk))


def test_after_minutes_without_a_tick_monitors_are_unknown_and_each_is_checked_once():
    """The outage's missed checks are not made up: one check each, on a new grid."""
    stopped = timezone.now()
    monitors = [
        create_monitor(
            name=f"backend {n}",
            url=f"https://backend{n}.example.com",
            is_public=True,
            last_checked_at=stopped,
            next_check_at=stopped + timedelta(seconds=60),
        )
        for n in range(3)
    ]
    back = stopped + timedelta(minutes=10)

    page = status_page.build_status_page(back)
    assert [m["state"] for m in page["monitors"]] == ["unknown"] * 3
    due = services.claim_due_monitors(back)
    assert sorted(due) == [(m.pk, m.interval_s) for m in monitors]
    assert services.claim_due_monitors(back + timedelta(seconds=10)) == []


# --- the queue ----------------------------------------------------------------------


def test_a_reset_that_cannot_be_queued_answers_503_whoever_asks(
    redis_valve, alice, settings, monkeypatch
):
    """The queue's Redis alone is down: the request was counted."""
    settings.PULSE_EMAIL_HOST = "relay.example"
    settings.PULSE_EMAIL_FROM = "pulse@example.com"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"

    def broker_down(*args: Any) -> None:
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(send_password_reset, "delay", broker_down)

    answers = [
        TenantClient().post("/password-reset", {"email": email}, format="json")
        for email in (EMAIL, "nobody@example.com")
    ]

    assert [(r.status_code, r["Retry-After"]) for r in answers] == [(503, "5")] * 2
    assert answers[0].json() == answers[1].json()
