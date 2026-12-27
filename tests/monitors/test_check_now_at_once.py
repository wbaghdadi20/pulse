"""How many "check now" run at once: each keeps an API process waiting for someone
else's server (docs/adr/0010-check-deadline.md, amended 2026-12-26). Another request is
another database session here, as it is in another process."""

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import psycopg
import pytest
from django.db import connection

from accounts.models import User
from core import places
from core.errors import TooManyAttemptsError
from monitors import at_once, services
from monitors.models import Monitor
from monitors.verdict import Observation
from orgs.models import Membership, Organization
from orgs.policy import Actor, KeyKind
from tests.conftest import (
    FakeCheck,
    client_for,
    create_monitor,
    membership_of,
    organization,
)

HELD = """
SELECT count(*) FROM pg_locks JOIN pg_database d ON d.oid = pg_locks.database
WHERE locktype = 'advisory' AND datname = current_database()
"""


@pytest.fixture(autouse=True)
def three_processes(settings) -> None:
    settings.WEB_CONCURRENCY = 3


@contextmanager
def another_session() -> Iterator[psycopg.Connection]:
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        # A lock left behind fails the next test instead of keeping it waiting.
        other.execute("SET lock_timeout = '5s'")
        yield other
        # Closing alone frees them only once Postgres notices, too late for the next line.
        with suppress(psycopg.OperationalError):  # a test may have killed it
            other.execute("SELECT pg_advisory_unlock_all()")


def hold_as(other: psycopg.Connection, org: Organization, process: int = 0) -> None:
    """What a "check now" of this organization holds while it waits."""
    other.execute(
        "SELECT pg_advisory_lock(%s, %s), pg_advisory_lock(%s, %s)",
        [at_once.ORGANIZATION_LOCK, org.pk, places.PROCESS_LOCK, process],
    )


def locks_held() -> int:
    with connection.cursor() as cursor:
        cursor.execute(HELD)
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def test_a_second_one_of_the_organization_is_429_and_calls_nothing(
    api, monitor, fake_check: FakeCheck
):
    with another_session() as other:
        hold_as(other, organization("acme"))
        refused = api.post(f"/monitors/{monitor.pk}/check/")

    assert refused.status_code == 429
    assert refused["Retry-After"] == "5"
    assert refused.json()["limit"] == "checks_now_at_once"
    assert fake_check.calls == []


@pytest.mark.parametrize(
    ("held_by", "place"), [("acme", "organization"), ("globex", "process")]
)
def test_a_refusal_leaves_one_log_line_naming_the_limit(
    api, monitor, fake_check, settings, caplog, held_by, place
):
    settings.WEB_CONCURRENCY = 2
    with (
        another_session() as other,
        caplog.at_level(logging.INFO, logger="core.places"),
    ):
        hold_as(other, organization(held_by))
        api.post(f"/monitors/{monitor.pk}/check/")

    (line,) = [r for r in caplog.records if r.name == "core.places"]
    assert line.getMessage() == "check_now_refused"
    assert (line.limit, line.place) == ("checks_now_at_once", place)


def test_another_organization_checks_meanwhile(api, monitor, fake_check):
    with another_session() as other:
        hold_as(other, organization("globex"))
        assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200


@pytest.mark.parametrize(
    ("processes", "held", "status"),
    [(3, 1, 200), (3, 2, 429), (2, 1, 429), (1, 0, 200), (1, 1, 429)],
)
def test_one_process_stays_free_for_the_rest_of_the_api(
    api, monitor, fake_check, settings, processes, held, status
):
    settings.WEB_CONCURRENCY = processes
    with another_session() as other:
        for process in range(held):
            hold_as(other, organization("globex"), process)
        assert api.post(f"/monitors/{monitor.pk}/check/").status_code == status


def test_a_killed_request_frees_its_place_at_once(api, monitor, fake_check):
    with another_session() as other:
        hold_as(other, organization("acme"))
        pid = other.info.backend_pid
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])

        assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200


def test_one_after_another_all_run_and_leave_no_lock(api, monitor, fake_check):
    for _ in range(3):
        assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200

    assert locks_held() == 0


@pytest.mark.parametrize("held_by", ["acme", "globex"])
def test_a_refused_one_leaves_no_lock(api, monitor, fake_check, settings, held_by):
    settings.WEB_CONCURRENCY = 2
    with another_session() as other:
        hold_as(other, organization(held_by))
        assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 429
        assert locks_held() == 2


def test_a_check_that_breaks_leaves_no_lock(api, monitor, monkeypatch):
    def broken(monitor: Monitor) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr("monitors.services.probe", broken)

    with pytest.raises(RuntimeError, match="a bug"):
        api.post(f"/monitors/{monitor.pk}/check/")

    assert locks_held() == 0


def test_a_role_that_may_not_check_is_told_so_first(monitor, fake_check):
    reader = User.objects.create_user("reader@example.com")
    membership_of(reader, role=Membership.Role.MEMBER)
    with another_session() as other:
        hold_as(other, organization("acme"))
        assert (
            client_for(reader).post(f"/monitors/{monitor.pk}/check/").status_code == 403
        )


def test_a_scheduled_check_does_not_wait_for_one(monitor, fake_check):
    with another_session() as other:
        hold_as(other, organization("acme"))
        services.check_monitor(monitor)

    assert fake_check.calls == [monitor]


def test_two_at_the_same_moment_make_one_call(committed, monkeypatch):
    monitor = create_monitor(contact=None)
    robot = Actor("admin", {}, None, key_id=1, key_kind=KeyKind.SERVICE)
    calling, answer = threading.Event(), threading.Event()
    target = FakeCheck()

    def waits(monitor: Monitor) -> Observation:
        calling.set()
        assert answer.wait(20)
        return target.probe(monitor)

    monkeypatch.setattr("monitors.services.probe", waits)
    outcomes: list[str] = []

    def click() -> None:
        try:
            with committed:
                outcomes.append(services.check_monitor_now(robot, monitor)["outcome"])
        except TooManyAttemptsError:
            outcomes.append("refused")
        finally:
            connection.close()

    first, second = (threading.Thread(target=click) for _ in range(2))
    first.start()
    assert calling.wait(20)
    second.start()
    second.join(20)
    answer.set()
    first.join(20)

    assert outcomes == ["refused", "up"]
    assert len(target.calls) == 1
