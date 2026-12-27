"""Alerts: one row per incident event, one notification per row, delivered to each
destination by the delivery machine (docs/adr/0054). What the machine does with a
delivery (retries, order, pacing): tests/notifications/test_deliveries.py.

Receivers are the `receiver` fixture: an httpx MockTransport behind core.outbound,
answering by host. `send` runs a delivery's task as a message would.
"""

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from django.core import mail as django_mail
from django.db import connection

from monitors import alerting, incident_rules, services, tasks
from monitors.models import Alert, Incident, Monitor
from notifications.models import (
    Delivery,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    Notification,
    Reason,
)
from notifications.secrets import credentials_of
from notifications.strategies import SIGNATURE_HEADER, slack_escaped
from orgs.policy import Actor, SecondFactor
from teams.models import Team
from tests.conftest import (
    create_monitor,
    create_route,
    create_team,
    default_owner,
    membership_of,
)
from tests.notifications import conftest as deliveries
from tests.notifications.conftest import START, due, webhook
from tests.notifications.test_channels import email_destination, slack_destination

pytestmark = pytest.mark.django_db

# The delivery machine's fixtures, for this directory too.
clock = deliveries.clock
mail_on = deliveries.mail_on
receiver = deliveries.receiver
send = deliveries.send

HOST = "hooks.acme.test"


@pytest.fixture
def general(acme) -> Destination:
    return webhook("general", HOST)


@pytest.fixture
def incident(monitor, clock) -> Incident:
    return Incident.objects.create(monitor=monitor, cause="timeout", opened_at=START)


def deliveries_of(alert: Alert) -> list[Delivery]:
    assert alert.notification_id is not None
    return list(Delivery.objects.filter(notification_id=alert.notification_id))


def queued(published) -> list[int]:
    return [
        m.args[0] for m in published if m.task == "notifications.tasks.send_delivery"
    ]


def opened(incident: Incident) -> Alert:
    alert = alerting.queue_alert(incident, Alert.Kind.OPENED)
    assert alert is not None
    return alert


# --- producing --------------------------------------------------------------------


def test_a_monitors_group_key_is_the_one_the_purge_reads():
    """Stored on every alert's notification: changing it orphans the stored ones."""
    assert alerting.group_key_for_monitor(42) == "monitor:42"


def test_opening_an_incident_gives_one_pending_delivery_per_usable_destination(
    monitor, general, clock, published, django_capture_on_commit_callbacks
):
    off = webhook("off", "off.acme.test")
    Destination.objects.filter(pk=off.pk).update(status=DestinationStatus.INACTIVE)
    webhook("gone", "gone.acme.test", deleted=True)

    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(monitor)

    alert = Alert.objects.get(incident=incident)
    assert alert.kind == Alert.Kind.OPENED
    (delivery,) = deliveries_of(alert)
    assert (delivery.destination_id, delivery.status) == (general.pk, "pending")
    notification = alert.notification
    assert notification is not None
    assert (
        notification.kind,
        notification.dedup_key,
        notification.ordering_key,
        notification.group_key,
        notification.closes,
    ) == (
        "incident.opened",
        f"alert:{alert.pk}",
        f"incident:{incident.pk}",
        alerting.group_key_for_monitor(monitor.pk),
        False,
    )
    assert queued(published) == [delivery.pk]


def test_an_organization_without_destinations_records_the_alert_and_sends_nothing(
    monitor, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(monitor)

    alert = Alert.objects.get(incident=incident)
    assert alert.notification_id is not None
    assert deliveries_of(alert) == []
    assert queued(published) == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (None, "no_matching_route"),
        (DestinationStatus.INACTIVE, "destination_not_usable"),
    ],
)
def test_an_alert_that_reaches_nobody_is_logged_once_with_ids_and_the_reason(
    monitor, status, reason, caplog, django_capture_on_commit_callbacks
):
    if status is not None:
        webhook("general", HOST)
        Destination.objects.update(status=status)
    caplog.set_level("INFO", logger="monitors.alerting")

    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(monitor)
        incident_rules.resolve_incident(incident)

    alert = Alert.objects.get(incident=incident, kind=Alert.Kind.OPENED)
    (record,) = [r for r in caplog.records if "alert_not_routed" in r.getMessage()]
    assert record.getMessage() == f"alert_not_routed: alert {alert.pk}, {reason}"
    assert vars(record)["monitor_id"] == monitor.pk
    assert (vars(record)["alert_id"], vars(record)["reason"]) == (alert.pk, reason)


def test_a_destination_routed_since_hears_the_next_incident(monitor, general):
    webhook("second", "second.acme.test")

    incident = incident_rules.open_incident_for(monitor)

    alert = Alert.objects.get(incident=incident)
    assert [d.destination.name for d in deliveries_of(alert)] == ["general", "second"]


def test_an_incident_keeps_the_severity_it_opened_with(monitor, clock):
    """And its ending goes to those told the opening, whatever routes say now."""
    everything = webhook("general", HOST, routed=False)
    route = create_route(everything)
    create_route(webhook("on-call", "on-call.acme.test", routed=False), min_severity=30)
    Monitor.objects.filter(pk=monitor.pk).update(severity=20)
    incident = incident_rules.open_incident_for(monitor)
    Monitor.objects.filter(pk=monitor.pk).update(severity=30)
    route.enabled = False
    route.save()

    standing = incident_rules.reread_window(monitor)
    assert standing is not None
    incident_rules.resolve_incident(standing.open_now["availability"])

    for kind in (Alert.Kind.OPENED, Alert.Kind.RESOLVED):
        alert = Alert.objects.get(incident=incident, kind=kind)
        assert [d.destination_id for d in deliveries_of(alert)] == [everything.pk]
        assert alert.notification is not None
        assert alert.notification.payload["body"]["severity"] == "warning"


def test_resolving_goes_to_each_destination_told_the_opening(incident, general, clock):
    opened(incident)
    later = webhook("later", "later.acme.test")  # made after the opening

    incident_rules.resolve_incident(incident, now=START + timedelta(minutes=5))

    resolved = Alert.objects.get(incident=incident, kind=Alert.Kind.RESOLVED)
    assert [d.destination_id for d in deliveries_of(resolved)] == [general.pk]
    assert later.pk not in [d.destination_id for d in deliveries_of(resolved)]
    notification = resolved.notification
    assert notification is not None
    assert (notification.kind, notification.closes, notification.occurred_at) == (
        "incident.resolved",
        True,
        START + timedelta(minutes=5),
    )


def test_resolving_twice_records_one_resolved_alert(incident, general, clock):
    """Two checks that each read it open: the second finds it ended and changes
    nothing."""
    stale = Incident.objects.get(pk=incident.pk)
    ended = incident.opened_at + timedelta(minutes=1)
    incident_rules.resolve_incident(incident, now=ended)
    incident_rules.resolve_incident(stale, now=ended + timedelta(minutes=1))

    assert list(Alert.objects.values_list("kind", flat=True)) == ["resolved"]
    assert Notification.objects.filter(kind="incident.resolved").count() == 1
    incident.refresh_from_db()
    assert incident.resolved_at == ended


def test_the_same_event_is_recorded_once(incident, general):
    first = alerting.queue_alert(incident, Alert.Kind.OPENED)
    second = alerting.queue_alert(incident, Alert.Kind.OPENED)

    assert first is not None
    assert second is None
    assert Alert.objects.filter(incident=incident).count() == 1
    assert Delivery.objects.count() == 1


def test_deliveries_are_queued_only_after_commit(incident, general, published):
    opened(incident)

    assert queued(published) == []  # the test transaction never commits


# --- what each receiver gets ------------------------------------------------------


def test_a_webhook_gets_the_signed_payload_with_the_incident_state(
    acme, incident, general, receiver, send
):
    (delivery,) = deliveries_of(opened(incident))

    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    (request,) = receiver.to(HOST)
    sealed = credentials_of(general)
    assert sealed is not None
    expected = hmac.new(
        sealed["secret"].encode(), request.content, hashlib.sha256
    ).hexdigest()
    assert request.headers[SIGNATURE_HEADER] == expected
    assert request.headers["webhook-id"] == str(delivery.public_id)
    body = json.loads(request.content)
    assert (body["event"], body["incident_state"]) == ("incident.opened", "open")
    assert body["resolved_at"] is None and body["downtime_seconds"] is None


def test_the_payload_is_the_documented_contract(
    acme, incident, general, receiver, send, clock
):
    """Every key a receiver can rely on, pinned."""
    opened(incident)
    resolved_at = START + timedelta(seconds=74)
    incident_rules.resolve_incident(incident, now=resolved_at)
    alert = Alert.objects.get(incident=incident, kind=Alert.Kind.RESOLVED)
    first, ending = Delivery.objects.order_by("sequence")
    send(first)
    due(ending, clock)

    send(ending)

    *_, request = receiver.to(HOST)
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "organization_id": str(acme.public_id),
        "organization": "acme",
        "alert_id": alert.pk,
        "event": "incident.resolved",
        "monitor": incident.monitor.name,
        "monitor_id": incident.monitor.pk,
        "team": None,
        "incident_id": incident.pk,
        "incident_kind": "availability",
        "severity": "critical",
        "cause": "timeout",
        "opened_at": incident.opened_at.isoformat(),
        "resolved_at": resolved_at.isoformat(),
        "downtime_seconds": 74,
        "closed_reason": "recovered",
        "incident_state": "resolved",
        "fallback": False,
    }


def bodies_of(incident: Incident) -> dict[str, dict[str, object]]:
    alerts = Alert.objects.filter(incident=incident).select_related("notification")
    return {
        alert.kind: alert.notification.payload["body"]
        for alert in alerts
        if alert.notification is not None
    }


def named(team: Team) -> dict[str, object]:
    return {"id": team.pk, "name": team.name}


def test_each_alert_names_the_team_its_monitor_was_in(monitor, clock):
    """The check that ends the incident read the monitor before it moved."""
    erp, payroll = create_team("ERP"), create_team("Payroll")
    Monitor.objects.filter(pk=monitor.pk).update(team=erp)
    incident = incident_rules.open_incident_for(monitor)
    Monitor.objects.filter(pk=monitor.pk).update(team=payroll)

    incident_rules.resolve_incident(incident)

    bodies = bodies_of(incident)
    assert bodies["opened"]["team"] == named(erp)
    assert bodies["resolved"]["team"] == named(payroll)


def test_a_retry_names_the_team_as_the_alert_did(
    monitor, general, receiver, send, clock
):
    """Renamed or left since: a receiver gets one body per alert."""
    erp = create_team("ERP")
    Monitor.objects.filter(pk=monitor.pk).update(team=erp)
    incident_rules.open_incident_for(monitor)
    Monitor.objects.filter(pk=monitor.pk).update(team=None)
    Team.objects.filter(pk=erp.pk).update(name="ERP systems")

    send(Delivery.objects.get())

    (request,) = receiver.to(HOST)
    assert json.loads(request.content)["team"] == named(erp)


def test_the_closed_alert_names_the_deleted_monitors_team(acme, general, clock):
    erp = create_team("ERP")
    monitor = create_monitor(team=erp)
    incident = incident_rules.open_incident_for(monitor)
    owner = membership_of(default_owner())

    services.delete_monitor(Actor.of(owner, SecondFactor.PROVEN), monitor)

    assert bodies_of(incident)["closed"]["team"] == named(erp)


def test_slack_and_mail_say_it_is_down_then_up_again(
    acme, monitor, receiver, send, clock, mail_on
):
    slack = slack_destination()
    mailbox = email_destination()
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    opened(incident)
    for delivery in Delivery.objects.order_by("pk"):
        send(delivery)
    clock.advance(minutes=14)
    incident_rules.resolve_incident(incident, now=clock.now)
    for delivery in Delivery.objects.filter(sequence=2).order_by("pk"):
        send(delivery)

    lines = [json.loads(r.content)["text"] for r in receiver.to("hooks.slack.com")]
    name, number = monitor.name, incident.pk
    assert lines == [
        f"[acme] {name} is down: timeout. Incident {number}, since 10:00 UTC.",
        f"[acme] {name} is up again after 14 min. Incident {number}.",
    ]
    down, up = django_mail.outbox
    assert down.subject == f"[Pulse] acme: {name} is down"
    assert up.subject == f"[Pulse] acme: {name} is up again"
    assert up.body.splitlines()[0] == lines[1]
    assert "Lasted: 14 min" in up.body
    assert Delivery.objects.filter(destination__in=[slack, mailbox]).count() == 4


def test_an_opening_first_sent_after_its_incident_ended_says_how_it_ended(
    acme, incident, general, receiver, send, clock
):
    """Opened 10:00, recovered 10:05, first attempt 10:15."""
    slack = slack_destination()
    opened(incident)
    incident_rules.resolve_incident(incident, now=START + timedelta(minutes=5))
    clock.to(START + timedelta(minutes=15))

    for delivery in Delivery.objects.filter(sequence=1).order_by("pk"):
        send(delivery)

    (hook,) = receiver.to(HOST)
    body = json.loads(hook.content)
    assert (body["event"], body["incident_state"]) == ("incident.opened", "resolved")
    assert body["opened_at"] == START.isoformat()
    (line,) = [json.loads(r.content)["text"] for r in receiver.to("hooks.slack.com")]
    assert line == (
        f"[acme] {incident.monitor.name} was down from 10:00 to 10:05 UTC, recovered "
        f"at 10:05. Incident {incident.pk}. Sent 15 minutes after the event."
    )
    assert Delivery.objects.filter(destination=slack).count() == 2


def test_mail_shows_only_the_origin_of_the_monitors_url(
    acme, receiver, send, clock, mail_on
):
    email_destination()
    monitor = create_monitor(
        url="https://user:pw@shop.acme.test:8443/hook/p4thtoken?token=s3cret&x=1#fr4g"
    )
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    opened(incident)

    send(Delivery.objects.get())

    (message,) = django_mail.outbox
    assert "URL: https://shop.acme.test:8443/…\n" in message.body
    sent = message.message().as_string() + message.body
    for secret in ("p4thtoken", "s3cret", "pw@", "fr4g", "token="):
        assert secret not in sent


def test_the_closed_alert_names_who_deleted_the_monitor(
    acme, monitor, receiver, send, clock
):
    slack_destination()
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    opened(incident)
    send(Delivery.objects.get())
    owner = membership_of(default_owner())

    services.delete_monitor(Actor.of(owner, SecondFactor.PROVEN), monitor)
    closing = Delivery.objects.get(sequence=2)
    due(closing, clock)
    send(closing)

    *_, last = receiver.to("hooks.slack.com")
    assert json.loads(last.content)["text"] == slack_escaped(
        f"[acme] closed: monitor {monitor.name} was deleted by "
        f"{default_owner().email}. Incident {incident.pk}."
    )


@pytest.mark.parametrize("kind", ["opened", "resolved", "closed"])
@pytest.mark.parametrize("state", ["open", "resolved", "closed"])
def test_pulses_own_wording_has_nothing_slack_reads_as_markup(
    acme, monitor, kind, state, clock
):
    """Slack escapes the whole line, so Pulse's own words must not need it."""
    incident = Incident.objects.create(monitor=monitor, cause="", opened_at=START)
    if state != "open":
        incident.resolved_at = START + timedelta(minutes=3)
        incident.closed_reason = (
            Incident.ClosedReason.MONITOR_DELETED
            if state == "closed"
            else Incident.ClosedReason.RECOVERED
        )
        incident.save()
    alert = Alert.objects.create(incident=incident, kind=kind)
    notification = alerting.notify_alert(alert, closed_by="carol@acme.test")

    message = alerting.render(notification, START)

    for text in (message.line, message.subject, message.text):
        assert not set(text) & set("&<>"), text


# --- a message of the previous release --------------------------------------------


def old_alert(incident: Incident, status: str = "pending") -> Alert:
    """As the previous release made it: no notification, its status column set."""
    alert = Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE alerts SET status = %s WHERE id = %s", [status, alert.pk]
        )
    return alert


def test_send_alert_hands_an_earlier_releases_pending_alert_to_deliveries_once(
    incident, general, published, django_capture_on_commit_callbacks
):
    alert = old_alert(incident)

    with django_capture_on_commit_callbacks(execute=True):
        tasks.send_alert(alert.pk)
        tasks.send_alert(alert.pk)

    alert.refresh_from_db()
    (delivery,) = deliveries_of(alert)
    assert delivery.destination_id == general.pk
    assert Notification.objects.count() == 1
    assert queued(published) == [delivery.pk]


@pytest.mark.parametrize("status", ["sent", "failed", "skipped"])
def test_send_alert_leaves_an_alert_the_previous_release_ended(
    incident, general, status
):
    alert = old_alert(incident, status)

    tasks.send_alert(alert.pk)

    alert.refresh_from_db()
    assert alert.notification_id is None
    assert not Delivery.objects.exists()


def test_send_alert_for_a_missing_row_does_nothing(general):
    tasks.send_alert(999_999)

    assert not Notification.objects.exists()


def test_skipped_deliveries_of_a_deleted_monitor_say_why(acme, monitor, general, clock):
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    opened(incident)

    services.delete_monitor(
        Actor.of(membership_of(default_owner()), SecondFactor.PROVEN), monitor
    )

    (delivery,) = Delivery.objects.all()
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.MONITOR_DELETED,
    )
