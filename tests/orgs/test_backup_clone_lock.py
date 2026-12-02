"""The backup service takes Pulse's clone lock to restore an organization, so that
no signup creates one at the same moment: both must name the same lock."""

import re
from pathlib import Path

from orgs import template

BACKUP = Path(__file__).resolve().parents[2] / "backup" / "backup.py"


def test_the_backup_service_takes_the_lock_signups_take():
    (value,) = re.findall(r"^CLONE_LOCK = ([\d_]+)$", BACKUP.read_text(), re.M)

    assert int(value) == template.CLONE_LOCK
