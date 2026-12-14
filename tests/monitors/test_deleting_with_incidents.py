"""Deleting a monitor with incidents open: each is closed as monitor_deleted, never
recovered; a receiver that may have been told it opened is told it closed, once;
an "opened" nobody tried to send is skipped; an ending already owed still goes."""

import json

import httpx
import pytest
from django.core.cache import cache

from monitors import clients, status_page, tasks
from monitors.models import Alert, Incident, Monitor
from tests.conftest import Published, create_monitor
from tests.monitors.test_alerts import Receiver, queued_alerts

pytestmark = pytest.mark.django_db


@pytest.fixture
def webhook(monkeypatch) -> Receiver:
    receiver = Receiver()
    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(transport=httpx.MockTransport(receiver.handle)),
    )
    return receiver


@pytest.fixture
def delete(api, monitor, django_capture_on_commit_callbacks):
    """Deletes the monitor through the API, running what waits for the commit."""

    def run() -> Monitor:
        with django_capture_on_commit_callbacks(execute=True):
            assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204
        return Monitor.all_objects.get(pk=monitor.pk)

    return run


def opened(
    monitor: Monitor,
    status: str = Alert.Status.SENT,
    attempts: int = 1,
    kind: str = Incident.Kind.AVAILABILITY,
) -> Incident:
    incident = Incident.objects.create(monitor=monitor, kind=kind, cause="down")
    Alert.objects.create(
        incident=incident, kind=Alert.Kind.OPENED, status=status, attempts=attempts
    )
    return incident


def alert(incident: Incident, kind: str) -> Alert:
    return Alert.objects.get(incident=incident, kind=kind)


def test_the_open_incident_closes_as_deleted_and_the_receiver_is_told(
    monitor, delete, webhook, published: list[Published]
):
    incident = opened(monitor)

    deleted = delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert incident.resolved_at == deleted.deleted_at
    closed = alert(incident, Alert.Kind.CLOSED)
    assert queued_alerts(published) == [closed.pk]

    tasks.send_alert(closed.pk)

    (request,) = webhook.requests
    body = json.loads(request.content)
    assert body["event"] == "incident.closed"
    assert body["closed_reason"] == "monitor_deleted"
    assert body["downtime_seconds"] is None
    assert body["resolved_at"] == deleted.deleted_at.isoformat()
    closed.refresh_from_db()
    assert closed.status == Alert.Status.SENT


def test_an_opened_alert_never_tried_is_skipped_and_nothing_closes_it(
    monitor, delete, webhook, published: list[Published]
):
    incident = opened(monitor, status=Alert.Status.PENDING, attempts=0)

    delete()

    first = alert(incident, Alert.Kind.OPENED)
    assert first.status == Alert.Status.SKIPPED
    assert not Alert.objects.filter(kind=Alert.Kind.CLOSED).exists()
    assert queued_alerts(published) == []

    tasks.send_alert(first.pk)  # its message, still queued

    assert webhook.requests == []
    first.refresh_from_db()
    assert (first.status, first.attempts) == (Alert.Status.SKIPPED, 0)


def test_an_opened_alert_tried_once_is_skipped_and_its_closing_sent(
    monitor, delete, webhook
):
    incident = opened(monitor, status=Alert.Status.PENDING, attempts=1)

    delete()

    assert alert(incident, Alert.Kind.OPENED).status == Alert.Status.SKIPPED
    tasks.send_alert(alert(incident, Alert.Kind.CLOSED).pk)
    assert [json.loads(r.content)["event"] for r in webhook.requests] == [
        "incident.closed"
    ]


def test_an_opened_alert_that_failed_every_attempt_still_gets_its_closing(
    monitor, delete, settings
):
    incident = opened(
        monitor,
        status=Alert.Status.FAILED,
        attempts=settings.PULSE_ALERT_MAX_ATTEMPTS,
    )

    delete()

    assert alert(incident, Alert.Kind.OPENED).status == Alert.Status.FAILED
    assert alert(incident, Alert.Kind.CLOSED).status == Alert.Status.PENDING


def test_an_earlier_incidents_resolved_alert_still_pending_is_sent(
    monitor, delete, webhook
):
    earlier = opened(monitor)
    Incident.objects.filter(pk=earlier.pk).update(
        resolved_at=earlier.opened_at, closed_reason=Incident.ClosedReason.RECOVERED
    )
    ending = Alert.objects.create(incident=earlier, kind=Alert.Kind.RESOLVED)

    delete()

    ending.refresh_from_db()
    assert ending.status == Alert.Status.PENDING
    tasks.send_alert(ending.pk)
    assert [json.loads(r.content)["event"] for r in webhook.requests] == [
        "incident.resolved"
    ]
    earlier.refresh_from_db()
    assert earlier.closed_reason == Incident.ClosedReason.RECOVERED


def test_both_kinds_open_are_both_closed(monitor, delete):
    down = opened(monitor, kind=Incident.Kind.AVAILABILITY)
    slow = opened(monitor, kind=Incident.Kind.LATENCY)

    delete()

    for incident in (down, slow):
        incident.refresh_from_db()
        assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
        assert alert(incident, Alert.Kind.CLOSED).status == Alert.Status.PENDING


def test_an_incident_with_no_opened_alert_gets_no_closing(monitor, delete):
    incident = Incident.objects.create(monitor=monitor, cause="opened by hand")

    delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert not Alert.objects.exists()


def test_a_monitor_in_maintenance_closes_the_same_way(monitor, delete):
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_until="2999-01-01T00:00:00Z"
    )
    incident = opened(monitor)

    delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert alert(incident, Alert.Kind.CLOSED).status == Alert.Status.PENDING


def test_deleting_in_acme_leaves_globex_untouched(
    monitor, delete, globex, django_capture_on_commit_callbacks
):
    Monitor.objects.filter(pk=monitor.pk).update(
        is_public=True, public_since="2026-01-01T00:00:00Z"
    )
    opened(monitor)
    with globex:
        theirs = create_monitor(None, name=monitor.name, is_public=True)
        their_incident = opened(theirs)
        status_page.get_status_page()

    delete()

    with globex:
        assert Monitor.objects.get(pk=theirs.pk).deleted_at is None
        their_incident.refresh_from_db()
        assert their_incident.resolved_at is None
        assert alert(their_incident, Alert.Kind.OPENED).status == Alert.Status.SENT
        assert cache.get(status_page.cache_key()) is not None


def test_a_last_attempt_failing_after_the_deletion_leaves_the_alert_skipped(
    monitor, monkeypatch, settings
):
    settings.PULSE_ALERT_MAX_ATTEMPTS = 1
    incident = opened(monitor, status=Alert.Status.PENDING, attempts=0)
    pk = alert(incident, Alert.Kind.OPENED).pk

    def deleted_while_sending(request: httpx.Request) -> httpx.Response:
        Alert.objects.filter(pk=pk).update(status=Alert.Status.SKIPPED)
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(transport=httpx.MockTransport(deleted_while_sending)),
    )

    tasks.send_alert(pk)

    assert Alert.objects.get(pk=pk).status == Alert.Status.SKIPPED
