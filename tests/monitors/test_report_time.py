"""How long a report may keep an API process (docs/adr/0065-reports-by-time.md, part 6).
Another request is another database session here, as it is in another process."""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import psycopg
import pytest
from django.db import connection
from redis.exceptions import RedisError

from core import places, ratelimit
from core.errors import TooManyAttemptsError
from monitors import at_once, daily, report_time
from monitors.errors import ReportTooSlow
from orgs.models import Organization
from tests.conftest import FakeCheck, organization

pytestmark = pytest.mark.django_db

ROUTES = ["", "teams/", "monitors/"]
HELD = """
SELECT count(*) FROM pg_locks JOIN pg_database d ON d.oid = pg_locks.database
WHERE locktype = 'advisory' AND datname = current_database()
"""


@pytest.fixture(autouse=True)
def two_processes(settings) -> None:
    settings.WEB_CONCURRENCY = 2


@pytest.fixture
def clock(monkeypatch) -> None:
    """One window for the whole test, whatever the minute says."""
    monkeypatch.setattr(report_time, "FREE_WINDOW_S", 10**9)


def takes(monkeypatch, seconds: float) -> None:
    """Each route's first statement, and so each report, takes this long."""
    first = daily.rolled_until

    def slowly() -> Any:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(%s)", [seconds])
        return first()

    monkeypatch.setattr("monitors.report_sums.daily.rolled_until", slowly)


@contextmanager
def a_place_held() -> Iterator[psycopg.Connection]:
    """By a "check now", a slow lookup or a long report of another organization."""
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        other.execute("SELECT pg_advisory_lock(%s, 0)", [places.PROCESS_LOCK])
        yield other
        # Closing alone frees them only once Postgres notices, too late for the next line.
        with suppress(psycopg.OperationalError):  # a test may have killed it
            other.execute("SELECT pg_advisory_unlock_all()")


def query(sql: str) -> Any:
    with connection.cursor() as cursor:
        cursor.execute(sql)
        row = cursor.fetchone()
    assert row is not None
    return row[0]


def spend_the_free_time(org: Organization) -> None:
    ratelimit.fixed_window(
        f"reports:{org.schema_name}",
        report_time.FREE_PER_WINDOW_MS,
        window_s=report_time.FREE_WINDOW_S,
        amount=report_time.FREE_PER_WINDOW_MS,
    )


# --- a report of ordinary length --------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_short_report_is_answered_while_every_place_is_held(api, monitor, route):
    with a_place_held():
        assert api.get(f"/reliability/{route}").status_code == 200


def test_the_free_time_is_each_organizations_own(api, clock, globex):
    spend_the_free_time(organization("globex"))

    with a_place_held():
        assert api.get("/reliability/").status_code == 200


# --- a long one -------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_long_report_is_computed_in_a_place(api, monitor, monkeypatch, route):
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    takes(monkeypatch, 0.1)

    assert api.get(f"/reliability/{route}").status_code == 200
    assert query(HELD) == 0


@pytest.mark.parametrize("route", ROUTES)
def test_a_long_report_with_no_place_free_is_a_429(
    api, monitor, monkeypatch, caplog, route
):
    monkeypatch.setattr(report_time, "FREE_S", 0.05)
    takes(monkeypatch, 0.1)

    with a_place_held(), caplog.at_level(logging.INFO, logger="core.places"):
        refused = api.get(f"/reliability/{route}")
        assert query(HELD) == 1

    assert refused.status_code == 429
    assert refused["Retry-After"] == "5"
    assert refused.json()["limit"] == "long_reports_at_once"
    (line,) = [r for r in caplog.records if r.name == "core.places"]
    assert line.getMessage() == "long_report_refused"
    assert (line.limit, line.place) == ("long_reports_at_once", "process")


def test_one_organization_has_one_place_where_there_are_several(
    api, monkeypatch, settings, clock
):
    settings.WEB_CONCURRENCY = 4
    spend_the_free_time(organization("acme"))
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        other.execute(
            "SELECT pg_advisory_lock(%s, %s)",
            [at_once.REPORT_LOCK, organization("globex").pk],
        )
        assert api.get("/reliability/").status_code == 200

        other.execute(
            "SELECT pg_advisory_lock(%s, %s)",
            [at_once.REPORT_LOCK, organization("acme").pk],
        )
        assert api.get("/reliability/").status_code == 429


def test_a_check_now_is_refused_while_a_long_report_has_the_only_place(
    api, monitor, fake_check: FakeCheck
):
    with a_place_held():
        refused = api.post(f"/monitors/{monitor.pk}/check/")

    assert refused.json()["limit"] == "checks_now_at_once"


# --- many short ones --------------------------------------------------------------------


def test_past_its_free_time_an_organization_needs_a_place(api, monkeypatch, clock):
    """Reports each short enough for any process, asked for many at a time."""
    monkeypatch.setattr(report_time, "FREE_PER_WINDOW_MS", 100)
    takes(monkeypatch, 0.06)

    with a_place_held():
        answers = [api.get("/reliability/").status_code for _ in range(4)]
    assert answers == [200, 200, 429, 429]

    assert api.get("/reliability/").status_code == 200


def test_a_refused_report_costs_the_database_nothing(api, monkeypatch, clock):
    spend_the_free_time(organization("acme"))
    computed: list[int] = []
    monkeypatch.setattr(
        "monitors.report_sums.daily.rolled_until", lambda: computed.append(1)
    )

    with a_place_held():
        assert api.get("/reliability/").status_code == 429

    assert computed == []


def test_without_redis_a_report_takes_a_place(monkeypatch, monitor):
    def down(*args: Any, **kwargs: Any) -> None:
        raise RedisError("down")

    monkeypatch.setattr(ratelimit, "peek", down)
    monkeypatch.setattr(ratelimit, "fixed_window", down)

    assert report_time.bounded(lambda: query(HELD)) == 2

    with a_place_held(), pytest.raises(TooManyAttemptsError):
        report_time.bounded(lambda: None)


# --- the deadline -----------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_a_report_past_the_deadline_is_a_503_and_leaves_nothing(
    api, monitor, monkeypatch, route
):
    monkeypatch.setattr(report_time, "FREE_S", 0.02)
    monkeypatch.setattr(report_time, "DEADLINE_S", 0.1)
    before = query("SHOW statement_timeout")
    takes(monkeypatch, 5)

    started = time.monotonic()
    answer = api.get(f"/reliability/{route}")

    assert time.monotonic() - started < 2
    assert answer.status_code == 503
    assert answer["Retry-After"] == "60"
    assert "took too long" in answer.json()["detail"]
    assert query(HELD) == 0
    assert query("SHOW statement_timeout") == before


def test_the_deadline_is_for_all_the_statements_together(monkeypatch):
    monkeypatch.setattr(report_time, "FREE_S", 0.02)
    monkeypatch.setattr(report_time, "DEADLINE_S", 0.2)
    ran: list[int] = []

    def many() -> None:
        for n in range(10):
            query("SELECT 1 FROM pg_sleep(0.05)")
            ran.append(n)

    with pytest.raises(ReportTooSlow):
        report_time.bounded(many)

    assert 1 <= len(ran) <= 4


# --- the place is given back ------------------------------------------------------------


@pytest.mark.parametrize("broken", [RuntimeError, SystemExit])
def test_a_report_that_breaks_gives_its_place_back(clock, broken):
    """SystemExit: how gunicorn ends a worker that is told to stop."""
    spend_the_free_time(organization("acme"))
    held: list[int] = []

    def breaks() -> None:
        held.append(query(HELD))
        raise broken

    with pytest.raises(broken):
        report_time.bounded(breaks)

    assert held == [2]
    assert query(HELD) == 0


def test_a_statement_that_fails_gives_its_place_back(clock):
    spend_the_free_time(organization("acme"))

    with pytest.raises(Exception, match="division by zero"):
        report_time.bounded(lambda: query("SELECT 1 / 0"))

    assert query(HELD) == 0


def test_a_killed_request_frees_its_place_at_once(api, clock):
    spend_the_free_time(organization("acme"))
    with a_place_held() as other:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(%s, 5000)", [other.info.backend_pid]
            )
        assert api.get("/reliability/").status_code == 200
