"""Deleting a monitor with incidents open: each is closed as monitor_deleted, never
recovered; a destination that may have been told it opened is told it closed, once;
an "opened" nobody tried to send is skipped; an ending already owed still goes
(docs/adr/0048, 0054)."""

import json
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from monitors import alerting, status_page
from monitors.models import Alert, Incident, Monitor
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from tests.conftest import Published, create_monitor
from tests.notifications import conftest as deliveries
from tests.notifications.conftest import due, webhook

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.test"

clock = deliveries.clock
receiver = deliveries.receiver
send = deliveries.send


@pytest.fixture
def general(acme) -> Destination:
    return webhook("general", HOST)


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
    status: str = DeliveryStatus.SENT,
    attempts: int = 1,
    kind: str = Incident.Kind.AVAILABILITY,
) -> Incident:
    """An open incident whose "opened" delivery to each destination is `status`
    after `attempts`."""
    incident = Incident.objects.create(monitor=monitor, kind=kind, cause="down")
    alerting.queue_alert(incident, Alert.Kind.OPENED)
    fields: dict[str, object] = {"status": status, "attempts": attempts}
    if status == DeliveryStatus.SENT:
        fields["sent_at"] = timezone.now()
    elif status == DeliveryStatus.FAILED:
        fields["reason"] = Reason.RETRY_WINDOW_ENDED
    elif status == DeliveryStatus.SENDING:
        fields["lease_token"] = uuid.uuid4()
        fields["lease_expires_at"] = timezone.now() + timedelta(minutes=1)
    Delivery.objects.filter(notification__alerts__incident=incident).update(**fields)
    return incident


def delivery_of(incident: Incident, kind: str) -> Delivery:
    return Delivery.objects.get(
        notification__alerts__incident=incident, notification__kind=f"incident.{kind}"
    )


def closings() -> list[Delivery]:
    return list(Delivery.objects.filter(notification__kind="incident.closed"))


def queued(published: list[Published]) -> list[int]:
    return [
        m.args[0] for m in published if m.task == "notifications.tasks.send_delivery"
    ]


def test_the_open_incident_closes_as_deleted_and_the_destination_is_told(
    monitor, general, delete, receiver, send, clock, published: list[Published]
):
    incident = opened(monitor)

    deleted = delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert incident.resolved_at == deleted.deleted_at
    (closing,) = closings()
    assert queued(published) == [closing.pk]
    due(closing, clock)

    send(closing)

    (request,) = receiver.to(HOST)
    body = json.loads(request.content)
    assert (body["event"], body["incident_state"]) == ("incident.closed", "closed")
    assert body["closed_reason"] == "monitor_deleted"
    assert body["downtime_seconds"] is None
    assert body["resolved_at"] == deleted.deleted_at.isoformat()
    assert closing.status == DeliveryStatus.SENT


def test_an_opened_delivery_never_tried_is_skipped_and_nothing_closes_it(
    monitor, general, delete, receiver, send, published: list[Published]
):
    incident = opened(monitor, status=DeliveryStatus.PENDING, attempts=0)

    delete()

    first = delivery_of(incident, "opened")
    assert (first.status, first.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.MONITOR_DELETED,
    )
    assert closings() == []
    assert queued(published) == []

    send(first)  # its message, still queued

    assert receiver.requests == []
    assert (first.status, first.attempts) == (DeliveryStatus.SKIPPED, 0)


def test_an_opened_delivery_tried_once_is_skipped_and_its_closing_sent(
    monitor, general, delete, receiver, send, clock
):
    incident = opened(monitor, status=DeliveryStatus.PENDING, attempts=1)

    delete()

    assert delivery_of(incident, "opened").status == DeliveryStatus.SKIPPED
    (closing,) = closings()
    due(closing, clock)
    send(closing)
    assert [json.loads(r.content)["event"] for r in receiver.to(HOST)] == [
        "incident.closed"
    ]


def test_an_opened_delivery_that_failed_every_attempt_still_gets_its_closing(
    monitor, general, delete
):
    incident = opened(monitor, status=DeliveryStatus.FAILED, attempts=9)

    delete()

    assert delivery_of(incident, "opened").status == DeliveryStatus.FAILED
    assert [c.status for c in closings()] == [DeliveryStatus.PENDING]


def test_an_opened_delivery_in_flight_is_not_skipped_and_its_closing_waits(
    monitor, general, delete
):
    incident = opened(monitor, status=DeliveryStatus.SENDING, attempts=1)

    delete()

    assert delivery_of(incident, "opened").status == DeliveryStatus.SENDING
    assert [c.status for c in closings()] == [DeliveryStatus.PENDING]


def test_an_earlier_incidents_resolved_delivery_still_pending_is_sent(
    monitor, general, delete, receiver, send, clock
):
    earlier = opened(monitor)
    Incident.objects.filter(pk=earlier.pk).update(
        resolved_at=earlier.opened_at, closed_reason=Incident.ClosedReason.RECOVERED
    )
    earlier.refresh_from_db()
    alerting.queue_alert(earlier, Alert.Kind.RESOLVED)

    delete()

    ending = delivery_of(earlier, "resolved")
    assert ending.status == DeliveryStatus.PENDING
    due(ending, clock)
    send(ending)
    assert [json.loads(r.content)["event"] for r in receiver.to(HOST)] == [
        "incident.resolved"
    ]
    earlier.refresh_from_db()
    assert earlier.closed_reason == Incident.ClosedReason.RECOVERED


def test_both_kinds_open_are_both_closed(monitor, general, delete):
    down = opened(monitor, kind=Incident.Kind.AVAILABILITY)
    slow = opened(monitor, kind=Incident.Kind.LATENCY)

    delete()

    for incident in (down, slow):
        incident.refresh_from_db()
        assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
        assert delivery_of(incident, "closed").status == DeliveryStatus.PENDING


def test_an_incident_with_no_opened_alert_gets_no_closing(monitor, general, delete):
    incident = Incident.objects.create(monitor=monitor, cause="opened by hand")

    delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert closings() == []


def test_a_monitor_in_maintenance_closes_the_same_way(monitor, general, delete):
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_until="2999-01-01T00:00:00Z"
    )
    incident = opened(monitor)

    delete()

    incident.refresh_from_db()
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert delivery_of(incident, "closed").status == DeliveryStatus.PENDING


def test_deleting_in_acme_leaves_globex_untouched(monitor, general, delete, globex):
    Monitor.objects.filter(pk=monitor.pk).update(
        is_public=True, public_since="2026-01-01T00:00:00Z"
    )
    opened(monitor, status=DeliveryStatus.PENDING, attempts=0)
    with globex:
        webhook("general", "hooks.globex.test")
        theirs = create_monitor(None, name=monitor.name, is_public=True)
        their_incident = opened(theirs, status=DeliveryStatus.PENDING, attempts=0)
        status_page.get_status_page()

    delete()

    with globex:
        assert Monitor.objects.get(pk=theirs.pk).deleted_at is None
        their_incident.refresh_from_db()
        assert their_incident.resolved_at is None
        assert delivery_of(their_incident, "opened").status == DeliveryStatus.PENDING
        assert closings() == []
        assert cache.get(status_page.cache_key()) is not None
