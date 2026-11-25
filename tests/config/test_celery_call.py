"""`celery -A config call <task>`, run as its own process the way `make rollup` and
the README run it: that process has not set Django up when it sends."""

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import redis

ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.fixture
def queue(settings) -> Iterator[tuple[str, redis.Redis]]:
    """A queue of its own on the real broker, which no worker reads, removed after."""
    name = f"test-celery-call-{uuid.uuid4().hex}"
    client = redis.Redis.from_url(settings.CELERY_BROKER_URL)
    yield name, client
    client.delete(name, f"_kombu.binding.{name}", f"_kombu.binding_permanent.{name}")
    client.close()


def celery_call(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "celery", "-A", "config", "call", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        # At DEBUG, the process's own log lines would share stdout with the id.
        env={**os.environ, "PULSE_LOG_LEVEL": "WARNING"},
        timeout=60,
        check=False,
    )


def test_celery_call_queues_the_roll_up_from_public(queue) -> None:
    name, client = queue

    result = celery_call("monitors.tasks.roll_up_checks", "--queue", name)

    assert result.returncode == 0, result.stderr
    task_id = result.stdout.strip()
    assert str(uuid.UUID(task_id)) == task_id
    assert client.llen(name) == 1
    message = json.loads(client.lpop(name))
    headers = message["headers"]
    assert headers["id"] == task_id
    assert headers["task"] == "monitors.tasks.roll_up_checks"
    # The roll-up loops over every organization from public; a worker refuses a
    # message naming a schema no organization has.
    assert headers["_schema_name"] == "public"
