"""Every state of the backups in one table: what happened, what the backup service
publishes, what /ready/backups answers and which example rule fires. docs/HEALTH.md has
the same table, held to this one."""

import importlib.util
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from core import backup_status, metrics

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "m" * 32
INTERVAL_H = 24  # so late is over 26 hours
REPOSITORY = {
    "PULSE_BACKUP_OFFSITE_REPOSITORY": "rest:https://storage.example/pulse/",
    "PULSE_BACKUP_OFFSITE_PASSWORD": "p",
}
SETTINGS = {
    "on": REPOSITORY,
    "refused": REPOSITORY | {"PULSE_BACKUP_OFFSITE_PASSWORD": ""},
    "fetch_only": REPOSITORY | {"PULSE_BACKUP_OFFSITE_FETCH_ONLY": "true"},
    "off": {"PULSE_BACKUP_OFFSITE_REPOSITORY": ""},
}


@dataclass(frozen=True)
class Case:
    what: str
    state: str
    alert: str | None
    good: float | None = None  # hours ago
    failing: float | None = None  # hours ago
    setup: str = "on"
    # With PULSE_OFFSITE_BACKUP_REQUIRED=false: 200, and no alert.
    excused: bool = False

    @property
    def answer(self) -> int:
        return 200 if self.state == "ok" else 503


def history(failing: str, old: str, never: str) -> list[Case]:
    """What can become of either kind of copy; the names are those of its rules."""
    return [
        Case("the last good one is in time, and none failed since", "ok", None, good=1),
        Case(
            "the latest failed, the last good one is in time", "failing", failing, 3, 1
        ),
        Case("the last good one is too old, and none failed", "late", old, 27),
        Case("the last good one is too old, and the latest failed", "late", old, 27, 1),
        Case("the last good one is dated after now", "future", old, -5),
        Case(
            "none was ever good, the first failed in time", "failing", failing, None, 1
        ),
        Case(
            "none was ever good, the first failed too long ago", "late", old, None, 27
        ),
        Case("none was ever made, and none failed", "missing", never),
    ]


DUMPS = history("PulseBackupFailing", "PulseBackupOld", "PulseBackupUnknown")
OFFSITE = [
    *history("PulseOffsiteCopyFailing", "PulseOffsiteCopyOld", "PulseOffsiteCopyOff"),
    Case(
        "a repository is set, its settings are refused, the last good one is in time",
        "refused",
        "PulseOffsiteCopyFailing",
        good=3,
        setup="refused",
    ),
    Case(
        "a repository is set, its settings are refused, none was ever good",
        "refused",
        "PulseOffsiteCopyFailing",
        setup="refused",
    ),
    Case(
        "a repository is set, its settings are refused, the last good one is too old",
        "late",
        "PulseOffsiteCopyOld",
        good=27,
        setup="refused",
    ),
    Case(
        "no repository is set",
        "off",
        "PulseOffsiteCopyOff",
        good=3,  # from before it was taken away
        setup="off",
        excused=True,
    ),
    Case(
        "this machine only fetches copies",
        "fetch_only",
        "PulseOffsiteCopyOff",
        good=3,
        setup="fetch_only",
        excused=True,
    ),
    Case(
        "`backup` could not say yet whether one is set up",
        "unknown",
        "PulseOffsiteCopyOff",
        setup="unknown",
    ),
]
NO_FILE = Case(
    "no status from `backup`, or one that cannot be read",
    "unknown",
    "PulseBackupUnknown, PulseOffsiteCopyOff",
)


class Stop(Exception):
    """The service reached its first dump, copy or nap."""


def stop(*_: object) -> Any:
    raise Stop


@pytest.fixture
def backup(tmp_path, monkeypatch, real_backup_status) -> ModuleType:
    """The real backup.py, its status file read by the real core.backup_status."""
    spec = importlib.util.spec_from_file_location(
        "pulse_backup", ROOT / "backup" / "backup.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pulse_backup", module)
    spec.loader.exec_module(module)
    monkeypatch.setenv("PGDATABASE", "pulse")
    (tmp_path / "dumps").mkdir()
    status = tmp_path / "status.json"
    monkeypatch.setattr(module, "STATUS", status)
    monkeypatch.setattr(backup_status, "STATUS", status)
    return module


def happened(backup: ModuleType, folder: Path, dumps: Case, offsite: Case) -> None:
    now = datetime.now(UTC)
    backup.publish_volume(folder, backup.Setup.ON, now)
    if dumps.good is not None:
        made = now - timedelta(hours=dumps.good)
        name = backup.dump_name(made)
        (folder / name).touch()
        backup.publish(folder, lambda status: status | backup.good_dump(name, made))
    if dumps.failing is not None:
        backup.mark_failing(folder, now - timedelta(hours=dumps.failing))
    if offsite.good is not None:
        copied = now - timedelta(hours=offsite.good)
        backup.record_offsite(folder, last_good="a", last_good_at=copied.isoformat())
    if offsite.failing is not None:
        failed = now - timedelta(hours=offsite.failing)
        backup.mark_offsite_failing(folder, failed, "unreachable")
    if offsite.setup == "unknown":  # a status lost while the service ran
        backup.STATUS.unlink()
        backup.publish(folder, lambda status: status | backup.good_dump(name, made))
    elif offsite.setup != "on":
        _, _, setup = backup.offsite_settings(SETTINGS[offsite.setup])
        with pytest.raises(Stop):
            backup.serve(folder, INTERVAL_H, 7, sleep=stop, make_dump=stop, setup=setup)


rules: dict[str, str] = {
    rule["alert"]: " ".join(rule["expr"].split())
    for group in yaml.safe_load(
        (ROOT / "deploy/prometheus/pulse-alerts.example.yml").read_text()
    )["groups"]
    for rule in group["rules"]
    if "pulse_backup" in rule["expr"]
}


def firing() -> set[str]:
    """The backups' rules, on the metrics as they are now. Their expressions are a few
    states joined by and and or, which promtool reads the same way."""
    figures = metrics._backups()

    def holds(selector: re.Match[str]) -> str:
        metric, copies, states = selector.groups()
        if not copies:
            return str(figures[metrics.series(metric)] == 1)
        return str(
            any(
                figures[metrics.series(metric, copies=copies, state=state)] == 1
                for state in states.split("|")
            )
        )

    found = set()
    for alert, expr in rules.items():
        said = re.sub(
            r'(pulse_\w+)(?:\{copies="(\w+)",state=~?"([\w|]+)"\})? == 1', holds, expr
        ).replace("and on()", "and")
        assert re.fullmatch(r"(True|False|and|or|[() ])+", said), (alert, expr)
        if eval(said):
            found.add(alert)
    return found


def alerts(case: Case) -> set[str]:
    return set(case.alert.split(", ")) if case.alert else set()


def asked(anon: Any) -> tuple[int, dict[str, str]]:
    answer = anon.get("/ready/backups", headers={"Authorization": f"Bearer {TOKEN}"})
    return answer.status_code, answer.json()["copies"]


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False], ids=["required", "not required"])
@pytest.mark.parametrize(
    ("dumps", "offsite"),
    [
        *[pytest.param(case, OFFSITE[0], id=f"dumps: {case.what}") for case in DUMPS],
        *[
            pytest.param(DUMPS[0], case, id=f"off-site: {case.what}")
            for case in OFFSITE
        ],
        pytest.param(NO_FILE, NO_FILE, id=NO_FILE.what),
    ],
)
def test_each_state_is_published_answered_and_alerted(
    anon, backup, tmp_path, settings, dumps, offsite, required
):
    settings.PULSE_METRICS_TOKEN = TOKEN
    settings.PULSE_BACKUP_INTERVAL_HOURS = INTERVAL_H
    settings.PULSE_OFFSITE_BACKUP_REQUIRED = required
    if dumps is not NO_FILE:
        happened(backup, tmp_path / "dumps", dumps, offsite)
        published = json.loads(backup_status.STATUS.read_text())
        assert published["offsite"]["setup"] == offsite.setup

    excused = offsite.excused and not required
    code = 200 if excused else max(dumps.answer, offsite.answer)

    assert asked(anon) == (code, {"dumps": dumps.state, "offsite": offsite.state})
    assert firing() == alerts(dumps) | (set() if excused else alerts(offsite))


def row(which: str, case: Case) -> str:
    answer = (
        f"{case.answer}; 200 when none is required" if case.excused else case.answer
    )
    alert = ", ".join(f"`{name}`" for name in sorted(alerts(case))) or "none"
    if case.excused:
        alert += "; none when none is required"
    return f"| {which} | {case.what} | `{case.state}` | {answer} | {alert} |"


def test_the_health_page_has_the_same_table():
    table = [
        *[row("dumps", case) for case in DUMPS],
        *[row("off-site", case) for case in OFFSITE],
        row("both", NO_FILE),
    ]
    page = (ROOT / "docs" / "HEALTH.md").read_text().splitlines()

    assert [
        line
        for line in page
        if line.startswith(("| dumps |", "| off-site |", "| both |"))
    ] == table
