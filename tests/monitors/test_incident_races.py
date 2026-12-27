"""Several checks of one monitor judged at once, each on its own connection: one
incident opens, with one whole set of evidence, and it ends once."""

import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connections
from django.utils import timezone

from monitors import incident_rules, status_page
from monitors.models import Alert, Check, Incident, Monitor
from orgs.models import Organization
from tests.conftest import create_monitor
from tests.teams.test_team_delete_race import while_the_first_holds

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


def test_an_incident_that_ends_while_its_monitor_is_published_leaves_the_page(
    committed, published
):
    monitor = create_monitor(contact=None, name="going-live")
    incident = incident_rules.open_incident_for(monitor)
    cache.set(status_page.cache_key(), "a page that says down")

    def publish() -> None:
        Monitor.objects.filter(pk=monitor.pk).update(
            is_public=True, public_since=timezone.now()
        )

    def resolve() -> None:
        with committed:
            incident_rules.resolve_incident(incident)

    while_the_first_holds(publish, resolve)

    assert cache.get(status_page.cache_key()) is None
