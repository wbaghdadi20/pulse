"""A monitor changed on another connection while the worker stands still in its first
probe: no second request goes to the target it had. The rows are committed for the
other connection to see them, so there is no test transaction."""

import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from django.db import connection

from core.db import database_clock
from monitors import services
from monitors.errors import MonitorNotFound
from monitors.models import Check, Monitor
from orgs.policy import Actor, SecondFactor
from tests.monitors.test_paused_worker import (
    PAUSE_S,
    healthy,
    stand_still,
    target,  # noqa: F401
)
from tests.monitors.test_soft_delete_races import scene  # noqa: F401


@pytest.fixture
def monitor(scene) -> Monitor:  # noqa: F811
    """A timeout shorter than the pause."""
    Monitor.objects.filter(pk=scene.monitor.pk).update(timeout_s=1)
    return Monitor.objects.get(pk=scene.monitor.pk)


def meanwhile(act: Callable[[], Any]) -> Callable[[httpx.Request], httpx.Response]:
    """Pulse stands still; before the answer is read, someone else commits `act`."""

    def handler(request: httpx.Request) -> httpx.Response:
        failed: list[BaseException] = []

        def run() -> None:
            try:
                act()
            except BaseException as error:
                failed.append(error)
            finally:
                connection.close()

        someone = threading.Thread(target=run)
        someone.start()
        someone.join()
        assert not failed, failed
        stand_still(PAUSE_S)
        return httpx.Response(200)

    return handler


def test_a_monitor_deleted_meanwhile_is_not_asked_again(scene, monitor, target):  # noqa: F811
    asked = target(meanwhile(scene.in_org(scene.delete)), healthy)

    with scene.org, pytest.raises(MonitorNotFound):
        services.check_monitor(monitor)

    assert asked.requests == 1
    with scene.org:
        assert not Check.objects.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://new.example.com/"},
        {"method": "HEAD"},
        {"timeout_s": 5},
        {"assertions": {"status": "ok"}},
        {"expected_status_codes": [204]},
        {"degraded_latency_ms": 700},
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_monitor_edited_meanwhile_is_not_asked_again(scene, monitor, target, change):  # noqa: F811
    """A second probe would use the old values. The first result stands, dated before
    the edit."""
    edited_at = []

    def edit() -> None:
        owner = Actor.of(scene.owner, SecondFactor.PROVEN)
        services.update_monitor(owner, scene.monitor, change)
        edited_at.append(database_clock())

    asked = target(meanwhile(scene.in_org(edit)), healthy)

    with scene.org:
        services.check_monitor(monitor)
        saved = Check.objects.get(monitor=monitor)

    assert asked.requests == 1
    assert saved.checked_at < edited_at[0]
