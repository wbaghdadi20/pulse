"""How long a request may wait for a name (docs/adr/0015-ssrf-guard.md, amended
2026-12-26). The resolver here is a stand-in that takes as long as a test says."""

import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import psycopg
import pytest
from django.db import connection
from redis.exceptions import RedisError
from rest_framework.test import APIClient

from accounts.models import User
from core import lookups, own_services, places, ratelimit, ssrf
from core.errors import TooManyAttemptsError, UnavailableError
from monitors.models import Monitor
from notifications.models import Destination
from orgs.models import Membership
from tests.conftest import MONITOR_PAYLOAD, client_for, membership_of, organization

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("one_clock_minute")]

PUBLIC = "93.184.216.34"
PRIVATE = "10.0.0.5"


@pytest.fixture(autouse=True)
def quick(monkeypatch, settings) -> None:
    """The same rule in a tenth of the time."""
    monkeypatch.setattr(lookups, "FREE_S", 0.05)
    monkeypatch.setattr(lookups, "DEADLINE_S", 0.2)
    settings.WEB_CONCURRENCY = 2


@pytest.fixture
def silent(monkeypatch) -> Iterator[list[str]]:
    """A resolver that never answers. Yields the names it was asked for."""
    asked: list[str] = []
    end = threading.Event()

    def resolve(host: str, port: int) -> list[str]:
        asked.append(host)
        end.wait(20)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure")

    monkeypatch.setattr(ssrf, "resolve", resolve)
    yield asked
    end.set()


def answers_after(seconds: float, address: str = PUBLIC) -> Callable[..., list[str]]:
    def resolve(host: str, port: int) -> list[str]:
        time.sleep(seconds)
        return [address]

    return resolve


@contextmanager
def every_place_taken() -> Iterator[None]:
    """As by a "check now" in another process."""
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as c:
        c.execute("SELECT pg_advisory_lock(%s, 0)", [places.PROCESS_LOCK])
        yield
        # Closing alone frees them only once Postgres notices, too late for the next line.
        c.execute("SELECT pg_advisory_unlock_all()")


def create(api, number: int = 0):
    body = {**MONITOR_PAYLOAD, "name": f"m{number}", "url": f"https://h{number}.test/"}
    return api.post("/monitors/", body, format="json")


def create_webhook(api):
    body = {"name": "hook", "type": "webhook", "url": "https://hooks.test/a"}
    return api.post("/destinations/", body, format="json")


def spend(milliseconds: int, caller: str = "") -> None:
    """Of the organization's minute, or of one caller's."""
    key = f"{lookups.spent_key()}:{caller}" if caller else lookups.spent_key()
    ratelimit.fixed_window(key, 1, amount=milliseconds)


def the_pause_ends() -> None:
    """As its key's expiry does."""
    assert ratelimit.counters.delete(lookups.paused_key())


def client_of(email: str, role: Membership.Role) -> APIClient:
    colleague = User.objects.create_user(email=email, password="a-long-passphrase")
    membership_of(colleague, role=role)
    return client_for(colleague)


# --- the deadline ---------------------------------------------------------------------


def test_a_monitor_whose_name_gets_no_answer_is_created_like_one_with_no_address(
    api, silent
):
    started = time.monotonic()

    assert create(api).status_code == 201
    assert time.monotonic() - started < 2
    assert silent == ["h0.test"]


def test_a_changed_url_that_gets_no_answer_is_kept_too(api, monitor, silent):
    changed = api.patch(
        f"/monitors/{monitor.pk}/", {"url": "https://new.test/"}, format="json"
    )
    assert changed.status_code == 200


def test_a_destination_whose_name_gets_no_answer_is_refused(api, silent):
    refused = create_webhook(api)

    assert refused.status_code == 400
    assert refused.json() == {"url": [lookups.NO_ANSWER]}
    assert not Destination.objects.exists()


def test_a_slow_answer_within_the_deadline_is_judged(api, monkeypatch):
    monkeypatch.setattr(ssrf, "resolve", answers_after(0.1, PRIVATE))

    assert create(api).status_code == 400
    assert create_webhook(api).status_code == 400
    assert not Monitor.objects.exists()


def test_the_lookups_of_pulses_own_services_have_the_deadline_too(
    api, monkeypatch, settings
):
    """A listed private host needs them; the name servers stop answering in between."""
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["hooks.test"]
    monkeypatch.setattr(own_services, "hosts", lambda: frozenset({"db"}))
    end = threading.Event()

    def resolve(host: str, port: int) -> list[str]:
        if host == "db":
            end.wait(20)
        return [PRIVATE]

    monkeypatch.setattr(ssrf, "resolve", resolve)
    try:
        refused = create_webhook(api)
    finally:
        end.set()

    assert refused.status_code == 400
    assert refused.json() == {"url": [lookups.NO_ANSWER]}


@pytest.fixture
def listed_private_host(monkeypatch, settings) -> None:
    """A save that takes three lookups: the host's, and Postgres's and Redis's."""
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["hooks.test"]
    monkeypatch.setattr(own_services, "hosts", lambda: frozenset({"db", "cache"}))


def private_after(seconds: float) -> Callable[..., list[str]]:
    addresses = {"hooks.test": [PRIVATE], "db": ["10.0.0.6"], "cache": ["10.0.0.7"]}

    def resolve(host: str, port: int) -> list[str]:
        time.sleep(seconds)
        return addresses[host]

    return resolve


def test_a_listed_private_host_is_saved_within_the_deadline(
    api, monkeypatch, listed_private_host
):
    monkeypatch.setattr(ssrf, "resolve", private_after(0.02))

    assert create_webhook(api).status_code == 201


def test_the_lookups_of_one_judgement_share_one_deadline(
    api, monkeypatch, listed_private_host
):
    """Each ends within it; the three together do not."""
    monkeypatch.setattr(ssrf, "resolve", private_after(0.12))

    refused = create_webhook(api)

    assert refused.status_code == 400
    assert refused.json() == {"url": [lookups.NO_ANSWER]}


def test_the_lookups_of_one_judgement_share_the_wait_without_a_place(
    api, monkeypatch, listed_private_host
):
    monkeypatch.setattr(ssrf, "resolve", private_after(0.03))

    with every_place_taken():
        refused = create_webhook(api)

    assert refused.status_code == 429
    assert refused.json()["limit"] == "slow_lookups_at_once"


# --- the last free process ------------------------------------------------------------


def test_with_no_place_a_slow_lookup_ends_early_with_429(api, silent, caplog):
    with every_place_taken(), caplog.at_level(logging.INFO, logger="core.places"):
        refused = create(api)

    assert refused.status_code == 429
    assert refused["Retry-After"] == "5"
    assert refused.json()["limit"] == "slow_lookups_at_once"
    assert not Monitor.objects.exists()
    (line,) = [r for r in caplog.records if r.name == "core.places"]
    assert line.getMessage() == "slow_lookup_refused"


def test_after_that_429_its_organization_looks_nothing_up_for_as_long(
    api, silent, globex
):
    """Each of many callers would otherwise keep a process for its half second."""
    bob = client_of("bob@acme.test", Membership.Role.ADMIN)
    with every_place_taken():
        create(api)

    for again in (create(bob, 1), create_webhook(api)):
        assert (again.status_code, again["Retry-After"]) == (429, "5")
        assert again.json()["limit"] == "slow_lookups_at_once"
    assert silent == ["h0.test"]

    with globex, pytest.raises(TimeoutError):
        lookups.resolve("other.test", 443, caller="alice", since=time.monotonic())
    the_pause_ends()
    assert create(api, 3).status_code == 201


def test_with_no_place_an_ordinary_lookup_is_not_refused(api, monkeypatch):
    monkeypatch.setattr(ssrf, "resolve", answers_after(0.01))
    with every_place_taken():
        assert create(api).status_code == 201
        assert create_webhook(api).status_code == 201


def test_a_slow_lookup_gives_its_place_back(api, silent):
    create(api)

    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as c:
        row = c.execute(
            "SELECT pg_try_advisory_lock(%s, 0)", [places.PROCESS_LOCK]
        ).fetchone()
    assert row == (True,)


def test_two_ordinary_lookups_at_the_same_moment_both_pass(committed, monkeypatch):
    """Each on its own connection, each still looking when the other starts."""
    both = threading.Barrier(2, timeout=10)

    def resolve(host: str, port: int) -> list[str]:
        both.wait()
        return [PUBLIC]

    monkeypatch.setattr(ssrf, "resolve", resolve)
    monkeypatch.setattr(lookups, "FREE_S", 5)
    found: list[list[str]] = []

    def request(host: str) -> None:
        try:
            with committed:
                found.append(
                    lookups.resolve(host, 443, caller="alice", since=time.monotonic())
                )
        finally:
            connection.close()

    threads = [
        threading.Thread(target=request, args=(h,)) for h in ("a.test", "b.test")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert found == [[PUBLIC], [PUBLIC]]


# --- an organization's time -----------------------------------------------------------


def test_a_script_that_creates_many_in_a_row_is_not_refused(api, settings):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 1000

    statuses = [create(api, number).status_code for number in range(120)]

    assert statuses == [201] * 120


def test_an_organization_out_of_time_is_429_before_any_lookup(api, silent):
    spend(lookups.PER_MINUTE_MS)

    for refused in (create(api), create_webhook(api)):
        assert refused.status_code == 429
        assert 0 < int(refused["Retry-After"]) <= 60
        assert refused.json()["limit"] == "lookup_seconds_per_minute"
    assert silent == []


def test_a_caller_out_of_time_leaves_the_others_theirs(api, monkeypatch):
    bob = client_of("bob@acme.test", Membership.Role.ADMIN)
    monkeypatch.setattr(ssrf, "resolve", answers_after(0.02))
    monkeypatch.setattr(lookups, "CALLER_PER_MINUTE_MS", 15)

    assert create(api).status_code == 201
    refused = create(api, 1)
    assert refused.status_code == 429
    assert refused.json()["limit"] == "lookup_seconds_per_minute"

    assert create(bob, 2).status_code == 201
    assert create_webhook(api).status_code == 201


def test_a_change_the_role_refuses_costs_its_caller_time(api, monkeypatch):
    carol = client_of("carol@acme.test", Membership.Role.MEMBER)
    monkeypatch.setattr(ssrf, "resolve", answers_after(0.02))
    monkeypatch.setattr(lookups, "CALLER_PER_MINUTE_MS", 15)

    assert create(carol).status_code == 403
    assert create(carol, 1).status_code == 429
    assert create(api, 2).status_code == 201


def test_each_organization_has_its_own_time(api, globex):
    with globex:
        spend(lookups.PER_MINUTE_MS)

    assert create(api).status_code == 201


@pytest.mark.parametrize("taken", [False, True], ids=["to the deadline", "refused"])
def test_a_slow_lookup_is_counted_however_it_ends(api, silent, monkeypatch, taken):
    monkeypatch.setattr(lookups, "PER_MINUTE_MS", 50)
    if taken:
        with every_place_taken():
            assert create(api).status_code == 429
        the_pause_ends()
    else:
        assert create(api).status_code == 201

    again = create(api, 1)
    assert again.json()["limit"] == "lookup_seconds_per_minute"
    assert silent == ["h0.test"]


def test_a_url_with_nothing_to_look_up_costs_nothing(api):
    spend(lookups.PER_MINUTE_MS)
    bad = {**MONITOR_PAYLOAD, "url": "not a url"}

    assert api.post("/monitors/", bad, format="json").status_code == 400


def test_time_that_cannot_be_counted_is_503(monkeypatch):
    def down(*args: object, **kwargs: object) -> None:
        raise RedisError("down")

    monkeypatch.setattr(ratelimit, "peek", down)

    with pytest.raises(UnavailableError):
        lookups.resolve("a.test", 443, caller="alice", since=time.monotonic())


def test_the_organization_of_this_test_is_the_one_counted():
    assert organization("acme").schema_name in lookups.spent_key()
    spend(lookups.PER_MINUTE_MS)
    with pytest.raises(TooManyAttemptsError):
        lookups.resolve("a.test", 443, caller="alice", since=time.monotonic())
