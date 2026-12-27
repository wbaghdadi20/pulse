"""Several checks of one monitor judged at once, each on its own connection: one
incident opens, with one whole set of evidence, and it ends once."""

import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.db import connections, transaction
from django.utils import timezone

from core.db import database_clock
from monitors import incident_rules
from monitors.models import Alert, Check, Incident, Monitor
from orgs.models import Organization
from tests.conftest import create_monitor
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us

AT_ONCE = 4


def at_once(org: Organization, act: Callable[[], Any]) -> list[Any]:
    """What `act` returned, or raised, on each of the connections."""
    ready, answers = threading.Barrier(AT_ONCE), []

    def run() -> None:
        try:
            with org:
                ready.wait(timeout=10)
                answers.append(act())
        except Exception as exc:
            answers.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run) for _ in range(AT_ONCE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return answers


def add_checks(monitor: Monitor, codes: str, minutes_ago: int) -> None:
    """One a minute, P or F."""
    for place, code in enumerate(codes):
        Check.objects.create(
            monitor=monitor,
            checked_at=timezone.now() - timedelta(minutes=minutes_ago - place),
            outcome="up" if code == "P" else "down",
            status_code=200 if code == "P" else 503,
            error_type=None if code == "P" else "wrong_status",
            latency_ms=12,
        )


@pytest.mark.parametrize(
    ("codes", "pattern", "passes"),
    [("FFF", "outage", 2), ("FP" * 8 + "F", "intermittent", 10)],
)
@pytest.mark.parametrize("attempt", range(3))
def test_checks_judged_at_once_open_one_incident_and_end_it_once(
    committed, published, settings, codes, pattern, passes, attempt
):
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2
    monitor = create_monitor(contact=None, interval_s=60, timeout_s=5)

    def judge() -> str:
        loaded = Monitor.objects.get(pk=monitor.pk)
        return incident_rules.evaluate_incidents(loaded)["availability"].value

    add_checks(monitor, codes, minutes_ago=30)
    assert sorted(map(str, at_once(committed, judge))) == ["nothing"] * 3 + ["open"]

    incident = Incident.objects.get(monitor=monitor)
    assert (incident.pattern, incident.recovery_passes) == (pattern, passes)
    assert (incident.status_code, incident.interval_s) == (503, 60)

    add_checks(monitor, "P" * passes, minutes_ago=passes)
    answers = at_once(committed, judge)
    assert set(map(str, answers)) <= {"resolve", "nothing"}, answers
    assert "resolve" in answers

    incident.refresh_from_db()
    assert incident.resolved_at is not None
    kinds = Alert.objects.filter(incident=incident).order_by("pk")
    assert [alert.kind for alert in kinds] == ["opened", "resolved"]
    assert Incident.objects.filter(monitor=monitor).count() == 1


def test_a_recovery_is_dated_after_what_it_waited_for(committed, published):
    """A fallback decided meanwhile, for one (docs/adr/0070)."""
    incident = incident_rules.open_incident_for(create_monitor(contact=None))

    def recover() -> None:
        try:
            with committed:
                incident_rules.resolve_incident(incident)
        finally:
            connections.close_all()

    recovery = threading.Thread(target=recover)
    with transaction.atomic():
        Incident.objects.select_for_update(no_key=True).get(pk=incident.pk)
        recovery.start()
        wait_until_someone_waits_for_us()
        still_held_at = database_clock()
    recovery.join(timeout=10)

    ended = Incident.objects.get(pk=incident.pk)
    assert ended.resolved_at is not None
    assert ended.resolved_at > still_held_at
    assert incident.resolved_at == ended.resolved_at
