"""/ready/pipeline: is Pulse doing its work? (docs/adr/0058)

Times are moved on the rows, relative to the database clock; nothing sleeps.
"""

import itertools
import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection

from core import pipeline
from core.db import database_clock
from monitors import progress, shares
from monitors.models import NEVER_DUE, Monitor
from monitors.progress import Progress
from monitors.tasks import CHECK_TIME_LIMIT_S
from orgs.models import Organization
from orgs.tenancy import current_schema
from tests.conftest import create_monitor

TOKEN = "m" * 32
SIGNALS = ["scheduler", "checking", "redis", "delivering"]
NAMES = (f"monitor {n}" for n in itertools.count())


@pytest.fixture(autouse=True)
def nothing_held_back(monkeypatch) -> None:
    monkeypatch.setattr(shares, "held_back", lambda: None)


@pytest.fixture(autouse=True)
def forgotten() -> Iterator[None]:
    """Each test starts with nothing kept and nothing logged by an earlier one."""
    pipeline.forget()
    yield
    pipeline.forget()


@pytest.fixture(autouse=True)
def worker_record(monkeypatch) -> list[Progress]:
    """What the worker recorded: a check finished 5 s ago, none waiting, and a tick 3 s ago. A test sets
    `worker_record[0]`."""
    record = [Progress(waiting_s=None, finished_s=5, ticked_s=3)]
    monkeypatch.setattr(progress, "read", lambda: record[0])
    return record


@pytest.fixture
def redis_up(monkeypatch) -> list[str]:
    """Both pings answer, without a Redis; each URL pinged is written here."""
    pinged: list[str] = []
    monkeypatch.setattr(pipeline, "ping", pinged.append)
    return pinged


def monitor(
    *,
    due_ago_s: float = -30,
    checked_ago_s: float | None = 10,
    interval_s: int = 60,
    age_s: float = 86_400,
    **fields: Any,
) -> Monitor:
    """A monitor in the current organization: due `due_ago_s` seconds ago (negative:
    in the future), checked `checked_ago_s` ago (None: never), created `age_s` ago."""
    now = database_clock()
    made = create_monitor(None, name=next(NAMES), interval_s=interval_s, timeout_s=5)
    Monitor.all_objects.filter(pk=made.pk).update(
        next_check_at=now - timedelta(seconds=due_ago_s),
        last_checked_at=(
            None if checked_ago_s is None else now - timedelta(seconds=checked_ago_s)
        ),
        created_at=now - timedelta(seconds=age_s),
        **fields,
    )
    return made


def stale(**fields: Any) -> Monitor:
    """Past its freshness limit: 180 s for a 60 s interval."""
    return monitor(checked_ago_s=200, **fields)


def signals() -> dict[str, bool]:
    return pipeline.verdicts()


# --- scheduler ----------------------------------------------------------------------


@pytest.mark.django_db
def test_a_monitor_due_61_s_ago_fails_the_scheduler_and_not_checking(redis_up):
    monitor(due_ago_s=61)
    monitor()

    assert signals() == {
        "scheduler": False,
        "checking": True,
        "redis": True,
        "delivering": True,
    }


@pytest.mark.django_db
def test_a_monitor_due_59_s_ago_is_on_time(redis_up):
    monitor(due_ago_s=59)

    assert signals()["scheduler"] is True


@pytest.mark.django_db
def test_the_scheduler_looks_in_every_organization(redis_up, globex):
    monitor()
    with globex:
        monitor(due_ago_s=120)

    assert signals()["scheduler"] is False


@pytest.mark.django_db
def test_a_deleted_monitor_is_never_late(redis_up):
    now = database_clock()
    made = monitor()
    Monitor.all_objects.filter(pk=made.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7), next_check_at=NEVER_DUE
    )

    assert signals()["scheduler"] is True


@pytest.mark.django_db
def test_a_monitor_in_maintenance_is_still_claimed_on_time(redis_up):
    """Checks run during a window: a late one there is a stopped scheduler too."""
    monitor(due_ago_s=120, maintenance_until=database_clock() + timedelta(hours=1))

    assert signals()["scheduler"] is False


@pytest.mark.django_db
def test_no_monitor_anywhere_is_ok(redis_up):
    assert signals() == dict.fromkeys(SIGNALS, True)


@pytest.mark.django_db
def test_a_member_shortening_an_interval_never_makes_pulse_degraded(
    api, anon, redis_up
):
    """No value an organization can write moves a signal (SECURITY.md 1). The
    monitor alone, checked 55 minutes ago, cut from an hour to a minute: due now,
    not 54 minutes ago, and at once past its new freshness limit."""
    shop = monitor(interval_s=3_600, due_ago_s=-300, checked_ago_s=3_300)

    response = api.patch(f"/monitors/{shop.pk}/", {"interval_s": 60}, format="json")

    assert response.status_code == 200, response.json()
    assert anon.get("/ready/pipeline").status_code == 200


# --- checking -----------------------------------------------------------------------


def waited(seconds: int | None, worker_record: list[Progress]) -> pipeline.Verdict:
    worker_record[0] = Progress(waiting_s=seconds, finished_s=None)
    return pipeline.checking()


@pytest.mark.django_db
def test_checks_waiting_more_than_120_s_with_none_finished_fail_checking(
    redis_up, worker_record
):
    worker_record[0] = Progress(waiting_s=121, finished_s=300)

    assert signals() == {
        "scheduler": True,
        "checking": False,
        "redis": True,
        "delivering": True,
    }
    assert pipeline.checking().reason.startswith(
        "checks queued 121 s ago and none finished since (the last 300 s ago)"
    )


@pytest.mark.django_db
def test_120_s_is_not_more(worker_record):
    assert waited(120, worker_record).ok is True


@pytest.mark.django_db
def test_nothing_waiting_is_ok_however_stale_the_monitors(worker_record):
    """The worker finishes what it is given: stale monitors are their targets'
    doing, a tenant's to write."""
    stale()
    monitor(checked_ago_s=None)

    assert waited(None, worker_record).ok is True


def test_the_window_outlasts_a_check_killed_at_its_time_limit():
    assert pipeline.CHECKS_WAITING_S > CHECK_TIME_LIMIT_S


@pytest.mark.django_db
def test_the_reason_counts_monitors_past_their_freshness_limit(worker_record):
    for _ in range(3):
        stale()
    monitor()

    assert waited(200, worker_record).reason == (
        "checks queued 200 s ago and none finished since (none in a day); "
        "3 of 4 counted monitors past their freshness limit"
    )


@pytest.mark.django_db
def test_monitors_not_expected_to_be_fresh_are_not_counted(worker_record):
    now = database_clock()
    stale(maintenance_until=now + timedelta(hours=1))
    monitor(checked_ago_s=None, age_s=120)  # created within its 180 s limit
    stale(restored_at=now - timedelta(seconds=120))  # restored within it
    stale(due_ago_s=120)  # left late: the scheduler's failure
    deleted = stale()
    Monitor.all_objects.filter(pk=deleted.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7), next_check_at=NEVER_DUE
    )
    stale(maintenance_until=now - timedelta(seconds=1))  # a window that has ended

    assert waited(200, worker_record).reason.endswith(
        "1 of 1 counted monitors past their freshness limit"
    )


@pytest.mark.django_db
def test_monitors_are_counted_across_organizations(worker_record, globex):
    stale()
    with globex:
        monitor()

    assert waited(200, worker_record).reason.endswith(
        "1 of 2 counted monitors past their freshness limit"
    )


@pytest.mark.parametrize(
    ("interval_s", "limit_s"), [(10, 180), (60, 180), (3_600, 10_800)]
)
@pytest.mark.django_db
def test_each_monitor_has_the_freshness_limit_of_the_status_page(
    worker_record, interval_s, limit_s
):
    monitor(interval_s=interval_s, checked_ago_s=limit_s - 5)
    monitor(interval_s=interval_s, checked_ago_s=limit_s + 5)

    assert waited(200, worker_record).reason.endswith(
        "1 of 2 counted monitors past their freshness limit"
    )


@pytest.mark.django_db
def test_stale_monitors_not_counted_still_fail_checking(worker_record, monkeypatch):
    def broken(now: Any) -> tuple[int, int]:
        raise RuntimeError("schema broken")

    monkeypatch.setattr(pipeline, "_counted_and_stale_here", broken)

    verdict = waited(200, worker_record)

    assert verdict.ok is False
    assert verdict.reason.endswith("stale monitors not counted")


# --- redis --------------------------------------------------------------------------


@pytest.mark.django_db
def test_redis_pings_the_broker_and_the_cache(redis_up, settings):
    assert signals()["redis"] is True
    assert redis_up == [settings.CELERY_BROKER_URL, settings.PULSE_REDIS_URL]


@pytest.mark.parametrize("broken", ["CELERY_BROKER_URL", "PULSE_REDIS_URL"])
@pytest.mark.django_db
def test_either_ping_failing_fails_redis(monkeypatch, settings, broken):
    def ping(url: str) -> None:
        if url == getattr(settings, broken):
            raise ConnectionError("Error 111 connecting to redis:6379. Refused.")

    monkeypatch.setattr(pipeline, "ping", ping)

    assert signals() == {
        "scheduler": True,
        "checking": True,
        "redis": False,
        "delivering": True,
    }


@pytest.mark.django_db
def test_the_real_pings_answer(settings):
    """Against the Redis the suite uses: broker and cache on the same server."""
    assert signals()["redis"] is True


# --- kept for 10 s, within a budget, never a 500 -------------------------------------


@pytest.mark.django_db
def test_a_second_call_within_10_s_asks_nothing(
    redis_up, monkeypatch, django_assert_num_queries
):
    now = [1_000.0]
    monkeypatch.setattr(pipeline, "monotonic", lambda: now[0])
    signals()

    now[0] += 9.9
    with django_assert_num_queries(0):
        signals()
    assert len(redis_up) == 2

    now[0] += 0.1
    signals()
    assert len(redis_up) == 4


@pytest.mark.django_db
def test_a_signal_that_raises_fails_alone_and_is_logged(redis_up, monkeypatch, caplog):
    def broken() -> pipeline.Verdict:
        raise RuntimeError("relation monitors does not exist")

    monkeypatch.setitem(pipeline.SIGNALS, "checking", broken)

    with caplog.at_level(logging.WARNING, logger="core.pipeline"):
        assert signals() == {
            "scheduler": True,
            "checking": False,
            "redis": True,
            "delivering": True,
        }
    assert "relation monitors does not exist" in caplog.text


@pytest.mark.django_db
@pytest.mark.starts_in_public
def test_one_organization_failing_fails_the_signal_and_leaves_the_connection_in_public(
    redis_up, monkeypatch, globex
):
    real = pipeline._late_here

    def late_here(now: Any) -> pipeline.Late:
        if current_schema() == globex.schema_name:
            raise RuntimeError("schema broken")
        return real(now)

    monkeypatch.setattr(pipeline, "_late_here", late_here)

    assert signals()["scheduler"] is False
    assert current_schema() == "public"


def statement_timeout() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        found: str = cursor.fetchone()[0]
    return found


def test_a_statement_over_the_budget_fails_its_signal_and_ends_with_it(
    committed: Organization, redis_up, monkeypatch, settings, caplog
):
    """Committed: the statement timeout is set for the signal's transaction, which a
    test transaction would outlive."""
    before = statement_timeout()

    def slow(now: Any) -> bool:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(5)")
        return False

    monkeypatch.setattr(pipeline, "_late_here", slow)
    settings.PULSE_DEPENDENCY_TIMEOUT_S = 1

    with caplog.at_level(logging.WARNING):
        found = signals()

    assert found["scheduler"] is False
    assert "canceling statement due to statement timeout" in caplog.text
    assert "scheduler is now failed: over budget after 0 organization(s)" in caplog.text
    assert "pipeline signal failed in" not in caplog.text
    assert statement_timeout() == before


def test_no_lock_of_an_organization_outlives_its_visit(
    committed: Organization, redis_up, monkeypatch
):
    """Committed: a test transaction would hold every lock to its end. Acme and
    globex are both visited."""
    held: dict[str, int] = {}

    def locks_of_others(now: Any) -> bool:
        Monitor.objects.exists()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks l"
                " JOIN pg_class c ON c.oid = l.relation"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE l.pid = pg_backend_pid()"
                " AND n.nspname LIKE 'org%%' AND n.nspname <> current_schema()"
            )
            held[current_schema()] = cursor.fetchone()[0]
        return False

    monkeypatch.setattr(pipeline, "_late_here", locks_of_others)

    signals()

    assert len(held) >= 2
    assert set(held.values()) == {0}


@pytest.mark.django_db
def test_organizations_past_the_budget_are_not_visited(
    redis_up, monkeypatch, caplog, globex
):
    """The first organization takes 100 s by the clock: the second is skipped."""
    clock = [0.0]
    visited: list[str] = []

    def slow(now: Any) -> bool:
        visited.append(current_schema())
        clock[0] += 100
        return False

    monkeypatch.setattr(pipeline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pipeline, "_late_here", slow)

    with caplog.at_level(logging.WARNING, logger="core.pipeline"):
        assert signals()["scheduler"] is False
    assert len(visited) == 1
    assert "over budget after 1 organization" in caplog.text


# --- logged when it changes ---------------------------------------------------------


@pytest.mark.django_db
def test_a_change_of_state_is_logged_once_each_way_with_its_reason(
    redis_up, monkeypatch, caplog
):
    now = [0.0]
    monkeypatch.setattr(pipeline, "monotonic", lambda: now[0])
    late = monitor(due_ago_s=120)

    def lines() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.name == "core.pipeline" and r.levelno == logging.WARNING
        ]

    with caplog.at_level(logging.INFO, logger="core.pipeline"):
        signals()
        assert lines() == [
            "pipeline signal scheduler is now failed: a monitor due more than 60 s "
            "ago in acme"
        ]

        now[0] += 10
        signals()
        assert len(lines()) == 1

        Monitor.objects.filter(pk=late.pk).update(
            next_check_at=database_clock() + timedelta(seconds=30)
        )
        now[0] += 10
        signals()
    assert lines()[1:] == ["pipeline signal scheduler is now ok"]


@pytest.mark.django_db
def test_a_first_ok_is_not_logged(redis_up, caplog):
    with caplog.at_level(logging.INFO, logger="core.pipeline"):
        signals()

    assert [r for r in caplog.records if r.name == "core.pipeline"] == []


# --- the endpoint -------------------------------------------------------------------


@pytest.fixture
def all_ok(monkeypatch) -> None:
    for name in list(pipeline.SIGNALS):
        monkeypatch.setitem(pipeline.SIGNALS, name, lambda: pipeline.OK)


@pytest.fixture
def scheduler_failed(monkeypatch, all_ok) -> None:
    monkeypatch.setitem(
        pipeline.SIGNALS, "scheduler", lambda: pipeline.Verdict(False, "late")
    )


def body_and_headers(response: Any) -> tuple[bytes, dict[str, str]]:
    headers = {
        k: v for k, v in response.headers.items() if k not in ("Date", "X-Request-ID")
    }
    return response.content, headers


@pytest.mark.usefixtures("all_ok")
def test_all_ok_is_200_with_the_status_only(anon):
    response = anon.get("/ready/pipeline")

    assert response.status_code == 200
    assert json.loads(response.content) == {"status": "ok"}
    assert response["Cache-Control"] == "no-store"


@pytest.mark.usefixtures("scheduler_failed")
def test_a_failed_signal_is_503_degraded_naming_nothing(anon):
    response = anon.get("/ready/pipeline")

    assert response.status_code == 503
    assert json.loads(response.content) == {"status": "degraded"}
    assert response["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "authorization",
    [
        f"Bearer {'x' * 32}",
        f"Basic {TOKEN}",
        f"bearer {TOKEN}",
        f"Bearer  {TOKEN}",
        f"Bearer {TOKEN} ",
        TOKEN,
        "Bearer ",
    ],
)
@pytest.mark.usefixtures("scheduler_failed")
def test_a_wrong_or_malformed_token_gets_the_same_answer_as_none(
    anon, settings, authorization
):
    settings.PULSE_METRICS_TOKEN = TOKEN
    without = anon.get("/ready/pipeline")

    anon.credentials(HTTP_AUTHORIZATION=authorization)
    with_it = anon.get("/ready/pipeline")

    assert with_it.status_code == without.status_code == 503
    assert body_and_headers(with_it) == body_and_headers(without)


@pytest.mark.usefixtures("scheduler_failed")
def test_with_no_token_set_nobody_gets_the_signals(anon, settings):
    settings.PULSE_METRICS_TOKEN = ""
    anon.credentials(HTTP_AUTHORIZATION="Bearer ")

    assert json.loads(anon.get("/ready/pipeline").content) == {"status": "degraded"}


@pytest.mark.usefixtures("scheduler_failed")
def test_the_token_shows_every_signal_and_nothing_else(anon, settings):
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    response = anon.get("/ready/pipeline")

    assert response.status_code == 503
    assert json.loads(response.content) == {
        "status": "degraded",
        "signals": {
            "scheduler": "failed",
            "checking": "ok",
            "redis": "ok",
            "delivering": "ok",
        },
        "held_back": None,
    }
    assert response["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_the_token_shows_what_is_held_back_and_the_answer_stays_ok(
    anon, settings, redis_up, monkeypatch
):
    settings.PULSE_METRICS_TOKEN = TOKEN
    monkeypatch.setattr(shares, "held_back", lambda: shares.HeldBack(1, 37, 112))
    without = anon.get("/ready/pipeline")

    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")
    with_it = anon.get("/ready/pipeline")

    assert json.loads(without.content) == {"status": "ok"}
    assert with_it.status_code == 200
    assert json.loads(with_it.content)["held_back"] == {
        "organizations": 1,
        "checks": 37,
        "longest_wait_s": 112,
    }


@pytest.mark.django_db
def test_a_call_with_the_token_reuses_what_a_call_without_it_computed(
    anon, settings, redis_up, django_assert_num_queries
):
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.get("/ready/pipeline")

    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")
    with django_assert_num_queries(0):
        response = anon.get("/ready/pipeline")

    assert set(json.loads(response.content)["signals"]) == set(SIGNALS)
    assert len(redis_up) == 2


@pytest.mark.usefixtures("scheduler_failed")
def test_the_token_is_never_logged(anon, settings, caplog):
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    with caplog.at_level(logging.DEBUG):
        anon.get("/ready/pipeline")

    assert TOKEN not in caplog.text


@pytest.mark.usefixtures("scheduler_failed")
def test_ready_keeps_its_answer_while_the_pipeline_fails(anon, monkeypatch):
    from core import readiness

    for name in list(pipeline.SIGNALS):
        monkeypatch.setitem(
            pipeline.SIGNALS, name, lambda: pipeline.Verdict(False, "down")
        )
    for name in list(readiness.CHECKS):
        monkeypatch.setitem(readiness.CHECKS, name, lambda: None)

    response = anon.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok"},
    }


def test_only_get_is_allowed(anon):
    response = anon.post("/ready/pipeline")

    assert response.status_code == 405
    assert "GET" in response["Allow"]
