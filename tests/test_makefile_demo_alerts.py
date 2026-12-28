"""`make demo-alerts` lists what the catcher received: alerts, destination tests and Slack lines."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")

SIGNATURE = "v1,0123456789abc" + "f" * 30 + "="

INCIDENT: dict[str, Any] = {
    "inbox": "acme-ops",
    "received_at": "2026-12-18T10:02:03.456789+00:00",
    "headers": {"webhook-signature": SIGNATURE},
    "body": {
        "version": 1,
        "event": "incident.opened",
        "organization": "acme",
        "monitor": "shop deep",
        "incident_id": 7,
        "incident_state": "open",
    },
}
PING: dict[str, Any] = {
    "inbox": "acme-ops",
    "received_at": "2026-12-18T10:00:01.000000+00:00",
    "headers": {"webhook-signature": SIGNATURE},
    "body": {
        "version": 1,
        "event": "ping",
        "organization": "acme",
        "destination_id": 3,
    },
}
SLACK: dict[str, Any] = {
    "inbox": "slack-T0001",
    "received_at": "2026-12-18T10:00:00.000000+00:00",
    "headers": {},
    "body": {"text": "Pulse test for destination ops channel"},
}


def demo_alerts(
    tmp_path: Path, received: list[dict[str, Any]]
) -> subprocess.CompletedProcess[str]:
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    (tmp_path / "received.json").write_text(json.dumps(received))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!/bin/sh\ncat {tmp_path / 'received.json'}\n")
    curl.chmod(0o755)
    return subprocess.run(
        ["make", "--no-print-directory", "demo-alerts"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_alerts_destination_tests_and_slack_lines_are_each_listed(tmp_path):
    result = demo_alerts(tmp_path, [INCIDENT, PING, SLACK])

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "10:02:03  acme-ops  incident.opened  shop deep  incident_state=open  "
        "signature=v1,0123456789abc...",
        "10:00:01  acme-ops  ping  destination=3  signature=v1,0123456789abc...",
        "10:00:00  slack-T0001  Pulse test for destination ops channel",
    ]


def test_an_empty_inbox_prints_nothing(tmp_path):
    result = demo_alerts(tmp_path, [])

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_an_alert_sent_after_its_organization_went_has_no_state(tmp_path):
    body = {
        key: value for key, value in INCIDENT["body"].items() if key != "incident_state"
    }
    result = demo_alerts(tmp_path, [INCIDENT | {"body": body}])

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "10:02:03  acme-ops  incident.opened  shop deep  incident_state=-  "
        "signature=v1,0123456789abc...",
    ]
