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


class CopyState(StrEnum):
    """What each means and answers: docs/HEALTH.md, "The backups"."""

    OK = "ok"
    FUTURE = "future"
    LATE = "late"
    FAILING = "failing"
    MISSING = "missing"
    UNKNOWN = "unknown"
    # The off-site copy only.
    REFUSED = "refused"
    FETCH_ONLY = "fetch_only"
    OFF = "off"


# In backup/backup.py, Setup: "on" makes copies, and their times tell the state.
ON = "on"
NOT_COPYING = {
    state.value: state
    for state in (CopyState.OFF, CopyState.FETCH_ONLY, CopyState.UNKNOWN)
}
OF_DUMPS = [
    state
    for state in CopyState
    if state not in (CopyState.REFUSED, CopyState.FETCH_ONLY, CopyState.OFF)
]
SETUPS = {ON, CopyState.REFUSED.value, *NOT_COPYING}


@dataclass(frozen=True)
class Copies:
    """The dumps, or their off-site copies. Times in Unix seconds."""

    last_good_at: int | None
    failing_since: int | None
    setup: str = ON


@dataclass(frozen=True)
class BackupStatus:
    dumps: Copies
    offsite: Copies


def read() -> BackupStatus | None:
    """None: no file, or one that is not a status."""
    try:
        record = json.loads(STATUS.read_bytes())
        offsite = record["offsite"]
        return BackupStatus(
            dumps=_copies(record, ON), offsite=_copies(offsite, offsite["setup"])
        )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None


def _copies(record: dict[str, Any], setup: str) -> Copies:
    if setup not in SETUPS:
        raise ValueError(f"not a setup: {setup!r}")
    return Copies(
        last_good_at=_seconds(record["last_good_at"]),
        failing_since=_seconds(record["failing_since"]),
        setup=setup,
    )


def _seconds(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= LAST_SECOND:
        raise ValueError(f"not a time in Unix seconds: {value!r}")
    return value


# --- /ready/backups -----------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    ok: bool
    dumps: CopyState
    offsite: CopyState


_last: Verdict | None = None


def verdict() -> Verdict:
    """Read each time: one small file. A change is logged, once in each process."""
    status = read()
    judged = judge(status)
    _log_change(judged, status)
    return judged


def judge(status: BackupStatus | None) -> Verdict:
    """The one place that decides, for the answer, the metrics and the alert rules."""
    dumps = state_of(status.dumps if status else None)
    offsite = state_of(status.offsite if status else None)
    accepted = {CopyState.OK}
    if settings.DEBUG:  # what is not there, never what went wrong
        accepted |= {CopyState.MISSING, *NOT_COPYING.values()}
    accepted_offsite = set(accepted)
    if not settings.PULSE_OFFSITE_BACKUP_REQUIRED:
        accepted_offsite |= {CopyState.OFF, CopyState.FETCH_ONLY}
    return Verdict(
        ok=dumps in accepted and offsite in accepted_offsite,
        dumps=dumps,
        offsite=offsite,
    )


def state_of(copies: Copies | None) -> CopyState:
    """Of two that hold, the more urgent: a copy that fails and is late is late."""
    if copies is None:
        return CopyState.UNKNOWN
    if copies.setup in NOT_COPYING:
        return NOT_COPYING[copies.setup]
    now = time()
    good_at, failing_since = copies.last_good_at, copies.failing_since
    if good_at is not None and good_at > now:
        return CopyState.FUTURE
    # With none ever made, late counts from the first failure.
    waiting_since = failing_since if good_at is None else good_at
    limit = timedelta(hours=settings.PULSE_BACKUP_INTERVAL_HOURS) + LATE
    if waiting_since is not None and now - waiting_since > limit.total_seconds():
        return CopyState.LATE
    if copies.setup == CopyState.REFUSED:
        return CopyState.REFUSED
    if failing_since is not None:
        return CopyState.FAILING
    return CopyState.MISSING if good_at is None else CopyState.OK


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
