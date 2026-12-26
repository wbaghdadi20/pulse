"""What api knows of the backups: the small file the backup service leaves in a volume
of its own, never the dumps (docs/adr/0066-metrics.md)."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The same path in backup/backup.py; compose.yaml mounts the volume on both sides.
STATUS = Path("/backup-status/status.json")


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
    if type(value) is not int or value < 0:
        raise ValueError(f"not a time in Unix seconds: {value!r}")
    return value
