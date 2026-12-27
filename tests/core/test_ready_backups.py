"""/ready/backups: could what was lost be restored? (docs/adr/0066-metrics.md)"""

import logging
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from core import backup_status, pipeline
from core.backup_status import BackupStatus, Copies
from monitors import progress
from monitors.progress import Progress

TOKEN = "m" * 32
LOGGER = "core.backup_status"
HOUR_S = 3600

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def forgotten() -> Iterator[None]:
    backup_status.forget()
    pipeline.forget()
    yield
    backup_status.forget()
    pipeline.forget()


@pytest.fixture(autouse=True)
def every_six_hours(settings) -> None:
    settings.PULSE_BACKUP_INTERVAL_HOURS = 6
    settings.PULSE_METRICS_TOKEN = TOKEN


def copies(
    ago_h: float | None = 1, *, failing: bool = False, setup: str = "on"
) -> Copies:
    """The last good one `ago_h` hours ago; None: never one."""
    now = int(time.time())
    return Copies(
        last_good_at=None if ago_h is None else now - int(ago_h * HOUR_S),
        failing_since=now - 60 if failing else None,
        setup=setup,
    )


OFF = copies(None, setup="off")


@pytest.fixture
def left(monkeypatch) -> Callable[[BackupStatus | None], None]:
    """What the backup service left for api to read."""

    def leave(status: BackupStatus | None) -> None:
        monkeypatch.setattr(backup_status, "read", lambda: status)

    return leave


def asked(anon: Any) -> tuple[int, dict[str, Any]]:
    answer = anon.get("/ready/backups", headers={"Authorization": f"Bearer {TOKEN}"})
    return answer.status_code, answer.json()


def told(dumps: str, offsite: str, *, ok: bool) -> tuple[int, dict[str, Any]]:
    return (200 if ok else 503), {
        "status": "ok" if ok else "degraded",
        "copies": {"dumps": dumps, "offsite": offsite},
    }


# --- development --------------------------------------------------------------------
# Every state outside it: tests/core/test_backup_states.py.


@pytest.mark.parametrize(
    ("status", "states"),
    [
        (None, ("unknown", "unknown")),
        (BackupStatus(copies(None), copies(None)), ("missing", "missing")),
        (BackupStatus(copies(), OFF), ("ok", "off")),
        (
            BackupStatus(copies(), copies(None, setup="fetch_only")),
            ("ok", "fetch_only"),
        ),
        (BackupStatus(copies(), copies(None, setup="unknown")), ("ok", "unknown")),
    ],
)
def test_in_development_what_is_not_there_does_not_fail_it(
    anon, left, settings, status, states
):
    left(status)
    settings.DEBUG = True

    assert asked(anon) == told(*states, ok=True)

    settings.DEBUG = False
    assert asked(anon) == told(*states, ok=False)


@pytest.mark.parametrize(
    ("dumps", "offsite", "states"),
    [
        (copies(8.1), copies(), ("late", "ok")),
        (copies(-1), copies(), ("future", "ok")),
        (copies(), copies(failing=True), ("ok", "failing")),
        (copies(), copies(setup="refused"), ("ok", "refused")),
    ],
)
def test_in_development_what_went_wrong_still_fails_it(
    anon, left, settings, dumps, offsite, states
):
    settings.DEBUG = True
    left(BackupStatus(dumps=dumps, offsite=offsite))

    assert asked(anon) == told(*states, ok=False)


# --- an installation that decided against an off-site copy --------------------------


@pytest.mark.parametrize(
    ("status", "states"),
    [
        (BackupStatus(copies(failing=True), OFF), ("failing", "off")),
        (BackupStatus(copies(8.1), OFF), ("late", "off")),
        (None, ("unknown", "unknown")),
    ],
)
def test_deciding_against_it_never_excuses_the_dumps(
    anon, left, settings, status, states
):
    settings.PULSE_OFFSITE_BACKUP_REQUIRED = False
    left(status)

    assert asked(anon) == told(*states, ok=False)


# --- apart from the pipeline --------------------------------------------------------


def test_a_missing_off_site_copy_never_hides_a_stopped_worker(anon, left, monkeypatch):
    left(BackupStatus(dumps=copies(), offsite=OFF))
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    record = [Progress(waiting_s=None, finished_s=5)]
    monkeypatch.setattr(progress, "read", lambda: record[0])

    assert anon.get("/ready/backups").status_code == 503
    assert anon.get("/ready/pipeline").status_code == 200

    pipeline.forget()
    record[0] = Progress(waiting_s=300, finished_s=None)
    assert anon.get("/ready/pipeline").status_code == 503


def test_it_answers_without_postgres_or_redis(anon, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert anon.get("/ready/backups").status_code == 200


# --- who sees what ------------------------------------------------------------------


@pytest.mark.parametrize(
    "authorization", [None, "", "Bearer", "Bearer wrong", TOKEN, f"bearer {TOKEN}"]
)
def test_anyone_learns_the_status_alone(anon, left, authorization):
    left(BackupStatus(dumps=copies(failing=True), offsite=OFF))
    headers = {} if authorization is None else {"Authorization": authorization}

    answer = anon.get("/ready/backups", headers=headers)

    assert answer.status_code == 503
    assert answer.json() == {"status": "degraded"}
    assert answer["Cache-Control"] == "no-store"


def test_with_no_token_set_nobody_learns_more(anon, settings):
    settings.PULSE_METRICS_TOKEN = ""

    answer = anon.get("/ready/backups", headers={"Authorization": "Bearer "})

    assert answer.json() == {"status": "ok"}


# --- the log ------------------------------------------------------------------------


def test_a_change_is_logged_once_with_its_times(anon, left, caplog):
    def said() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == LOGGER]

    dumps = copies(8.1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        anon.get("/ready/backups")
        assert said() == []

        left(BackupStatus(dumps=dumps, offsite=copies(failing=True)))
        anon.get("/ready/backups")
        anon.get("/ready/backups")

    (line,) = said()
    assert "dumps late" in line
    assert "off-site copies failing since" in line
    assert time.strftime("%Y-%m-%dT%H:%M", time.gmtime(dumps.last_good_at)) in line

    left(BackupStatus(dumps=copies(), offsite=copies()))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        anon.get("/ready/backups")
    assert said()[1:] == ["backups are now ok"]
