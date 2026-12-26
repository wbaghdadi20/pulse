"""The file the backup service writes, as api reads it (docs/adr/0066-metrics.md)."""

import json

import pytest

from core import backup_status
from core.backup_status import BackupStatus, Copies

GOOD_AT = 1_766_700_000
COPIED_AT = GOOD_AT - 3600


@pytest.fixture
def status_file(tmp_path, monkeypatch, real_backup_status):
    path = tmp_path / "status.json"
    monkeypatch.setattr(backup_status, "STATUS", path)
    return path


def record(**changes):
    return {
        "last_good_at": GOOD_AT,
        "last_good": "pulse-20261226T020000Z.dump",
        "failing_since": None,
        "offsite": None,
    } | changes


def test_a_good_dump_with_its_off_site_copy(status_file):
    copy = {"last_good_at": COPIED_AT, "last_good": "a.dump", "failing_since": None}
    status_file.write_text(json.dumps(record(offsite=copy)))

    assert backup_status.read() == BackupStatus(
        dumps=Copies(last_good_at=GOOD_AT, failing_since=None),
        offsite=Copies(last_good_at=COPIED_AT, failing_since=None),
    )


def test_an_off_site_copy_that_is_off_is_none(status_file):
    status_file.write_text(json.dumps(record(failing_since=GOOD_AT + 60)))

    assert backup_status.read() == BackupStatus(
        dumps=Copies(last_good_at=GOOD_AT, failing_since=GOOD_AT + 60), offsite=None
    )


def test_a_status_from_a_release_without_the_off_site_part_is_read(status_file):
    old = record()
    del old["offsite"]
    status_file.write_text(json.dumps(old))

    status = backup_status.read()

    assert status is not None
    assert status.offsite is None


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"[]",
        b"{}",
        json.dumps(record(last_good_at="yesterday")).encode(),
        json.dumps(record(last_good_at=True)).encode(),
        json.dumps(record(failing_since=-1)).encode(),
        json.dumps(record(last_good_at=10**12)).encode(),
        json.dumps(record(offsite=[])).encode(),
        json.dumps(record(offsite={"last_good_at": "x"})).encode(),
    ],
)
def test_a_file_that_is_not_a_status_is_none(status_file, content):
    status_file.write_bytes(content)

    assert backup_status.read() is None


def test_no_file_is_none(status_file):
    assert backup_status.read() is None
