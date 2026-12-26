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


def copies(ago_h: float | None = 1, *, failing: bool = False) -> Copies:
    """The last good one `ago_h` hours ago; None: never one."""
    now = int(time.time())
    return Copies(
        last_good_at=None if ago_h is None else now - int(ago_h * HOUR_S),
        failing_since=now - 60 if failing else None,
    )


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


# --- which states fail it -----------------------------------------------------------


def test_a_dump_and_its_off_site_copy_in_time_are_ok(anon, left):
    left(BackupStatus(dumps=copies(7.9), offsite=copies(7.9)))

    assert asked(anon) == told("ok", "ok", ok=True)


@pytest.mark.parametrize("development", [False, True])
@pytest.mark.parametrize(
    ("dumps", "offsite", "states"),
    [
        (copies(8.1), copies(), ("late", "ok")),
        (copies(failing=True), copies(), ("failing", "ok")),
        (copies(), copies(8.1), ("ok", "late")),
        (copies(), copies(failing=True), ("ok", "failing")),
        (copies(None, failing=True), copies(None), ("failing", "missing")),
    ],
)
def test_a_late_or_failing_copy_fails_everywhere(
    anon, left, settings, dumps, offsite, states, development
):
    settings.DEBUG = development
    left(BackupStatus(dumps=dumps, offsite=offsite))

    assert asked(anon) == told(*states, ok=False)


@pytest.mark.parametrize(
    ("status", "states"),
    [
        (None, ("unknown", "unknown")),
        (BackupStatus(copies(None), copies(None)), ("missing", "missing")),
        (BackupStatus(copies(), copies(None)), ("ok", "missing")),
        (BackupStatus(copies(), None), ("ok", "off")),
    ],
    ids=["no status", "no dump", "no off-site copy yet", "off-site copy off"],
)
def test_what_is_not_there_fails_outside_development_only(
    anon, left, settings, status, states
):
    left(status)

    assert asked(anon) == told(*states, ok=False)

    settings.DEBUG = True
    assert asked(anon) == told(*states, ok=True)


# --- an installation that decided against an off-site copy --------------------------


def test_an_off_site_copy_decided_against_is_no_alarm_and_is_still_told(
    anon, left, settings
):
    settings.PULSE_OFFSITE_BACKUP_REQUIRED = False
    left(BackupStatus(dumps=copies(), offsite=None))

    assert asked(anon) == told("ok", "off", ok=True)


@pytest.mark.parametrize(
    ("status", "states"),
    [
        (BackupStatus(copies(failing=True), None), ("failing", "off")),
        (BackupStatus(copies(8.1), None), ("late", "off")),
        (BackupStatus(copies(), copies(failing=True)), ("ok", "failing")),
        (BackupStatus(copies(), copies(8.1)), ("ok", "late")),
        (BackupStatus(copies(), copies(None)), ("ok", "missing")),
        (None, ("unknown", "unknown")),
    ],
)
def test_deciding_against_it_excuses_nothing_else(anon, left, settings, status, states):
    settings.PULSE_OFFSITE_BACKUP_REQUIRED = False
    left(status)

    assert asked(anon) == told(*states, ok=False)


# --- apart from the pipeline --------------------------------------------------------


def test_a_missing_off_site_copy_never_hides_a_stopped_worker(anon, left, monkeypatch):
    left(BackupStatus(dumps=copies(), offsite=None))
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
    left(BackupStatus(dumps=copies(failing=True), offsite=None))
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
