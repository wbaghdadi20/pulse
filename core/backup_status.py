"""What api knows of the backups: the small file the backup service leaves in a volume
of its own, never the dumps; and what /ready/backups says of it
(docs/adr/0066-metrics.md)."""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from time import time
from typing import Any

from django.conf import settings

log = logging.getLogger(__name__)

# The same path in backup/backup.py; compose.yaml mounts the volume on both sides.
STATUS = Path("/backup-status/status.json")
# As the backup container's own health check gives an off-site copy (docs/adr/0052).
# For the dumps it waits two intervals: here a late one is known sooner (docs/adr/0066).
LATE = timedelta(hours=2)
# Of the year 9999, past which Python has no date.
LAST_SECOND = 253_402_300_799


@dataclass(frozen=True)
class Copies:
    """The dumps, or their off-site copies. Times in Unix seconds."""

    last_good_at: int | None
    failing_since: int | None


@dataclass(frozen=True)
class BackupStatus:
    dumps: Copies
    offsite: Copies | None
    """None: the off-site copy is off."""


def read() -> BackupStatus | None:
    """None: no file, or one that is not a status."""
    try:
        record = json.loads(STATUS.read_bytes())
        offsite = record.get("offsite")
        return BackupStatus(
            dumps=_copies(record), offsite=None if offsite is None else _copies(offsite)
        )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None


def _copies(record: dict[str, Any]) -> Copies:
    return Copies(
        last_good_at=_seconds(record["last_good_at"]),
        failing_since=_seconds(record["failing_since"]),
    )


def _seconds(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= LAST_SECOND:
        raise ValueError(f"not a time in Unix seconds: {value!r}")
    return value


# --- /ready/backups -----------------------------------------------------------------


class CopyState(StrEnum):
    OK = "ok"
    FAILING = "failing"
    LATE = "late"
    MISSING = "missing"  # none was ever made
    OFF = "off"  # the off-site copy only: none is set up
    UNKNOWN = "unknown"  # the backup service left no status


@dataclass(frozen=True)
class Verdict:
    ok: bool
    dumps: CopyState
    offsite: CopyState


_last: Verdict | None = None


def verdict() -> Verdict:
    """Read each time: one small file. A change is logged, once in each process."""
    status = read()
    if status is None:
        dumps = offsite = CopyState.UNKNOWN
    else:
        dumps = _state(status.dumps)
        offsite = CopyState.OFF if status.offsite is None else _state(status.offsite)
    judged = Verdict(
        ok=dumps in _accepted() and offsite in _accepted() | _accepted_offsite(),
        dumps=dumps,
        offsite=offsite,
    )
    _log_change(judged, status)
    return judged


def _state(copies: Copies) -> CopyState:
    if copies.failing_since is not None:
        return CopyState.FAILING
    if copies.last_good_at is None:
        return CopyState.MISSING
    age = timedelta(seconds=time() - copies.last_good_at)
    if age > timedelta(hours=settings.PULSE_BACKUP_INTERVAL_HOURS) + LATE:
        return CopyState.LATE
    return CopyState.OK


def _accepted() -> set[CopyState]:
    if settings.DEBUG:
        return {CopyState.OK, CopyState.MISSING, CopyState.OFF, CopyState.UNKNOWN}
    return {CopyState.OK}


def _accepted_offsite() -> set[CopyState]:
    return set() if settings.PULSE_OFFSITE_BACKUP_REQUIRED else {CopyState.OFF}


def _log_change(judged: Verdict, status: BackupStatus | None) -> None:
    global _last
    before, _last = _last, judged
    if judged.ok:
        if before is not None and not before.ok:
            log.warning("backups are now ok")
        return
    if judged == before:
        return
    log.warning(
        "backups are now failed: %s; %s",
        _told("dumps", judged.dumps, status.dumps if status else None),
        _told("off-site copies", judged.offsite, status.offsite if status else None),
    )


def _told(which: str, state: CopyState, copies: Copies | None) -> str:
    said = f"{which} {state}"
    if copies is None or state is CopyState.OK:
        return said
    if copies.failing_since is not None:
        said += f" since {_when(copies.failing_since)}"
    if copies.last_good_at is not None:
        said += f", the last good one at {_when(copies.last_good_at)}"
    return said


def _when(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def forget() -> None:
    """As a new process: nothing logged yet."""
    global _last
    _last = None
