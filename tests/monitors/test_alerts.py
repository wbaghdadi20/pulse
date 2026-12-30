"""Alerts: one row per incident event, one notification per row, delivered to each
destination by the delivery machine (docs/adr/0054). What the machine does with a
delivery (retries, order, pacing): tests/notifications/test_deliveries.py.

Receivers are the `receiver` fixture: an httpx MockTransport behind core.outbound,
answering by host. `send` runs a delivery's task as a message would.
"""

import json
import logging
from datetime import timedelta

import pytest
from django.core import mail as django_mail
from django.db import connection, transaction
from django.utils import timezone

from monitors import alerting, incident_rules, services, tasks
from monitors.models import Alert, Incident
from notifications.models import (
    Delivery,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    Notification,
    Reason,
)
from notifications.strategies import slack_escaped
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from tests.conftest import create_monitor, default_owner, membership_of
from tests.notifications import conftest as deliveries
from tests.notifications.conftest import START, due, secret_of, verifies, webhook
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


def not_routed(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("alert_not_routed")]


def switch_off(destination: Destination) -> None:
    Destination.objects.filter(pk=destination.pk).update(
        status=DestinationStatus.INACTIVE
    )


@pytest.mark.parametrize("destinations", ["none", "inactive", "deleted"])
def test_an_opening_that_reaches_nobody_is_one_warning_with_ids_only(
    monitor, caplog, django_capture_on_commit_callbacks, destinations
):
    if destinations == "inactive":
        switch_off(webhook("off", HOST))
    if destinations == "deleted":
        webhook("gone", HOST, deleted=True)

    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(monitor)

    alert = Alert.objects.get(incident=incident)
    (line,) = not_routed(caplog)
    assert line.levelno == logging.WARNING
    assert (
        line.getMessage()
        == f"alert_not_routed: alert {alert.pk}, no_active_destination"
    )
    assert {
        name: getattr(line, name)
        for name in ("alert_id", "incident_id", "monitor_id", "reason")
    } == {
        "alert_id": alert.pk,
        "incident_id": incident.pk,
        "monitor_id": monitor.pk,
        "reason": "no_active_destination",
    }


def test_an_opening_that_reaches_a_destination_is_no_warning(
    monitor, general, clock, published, caplog, django_capture_on_commit_callbacks
):
    switch_off(webhook("off", "off.acme.test"))

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.open_incident_for(monitor)

    assert not_routed(caplog) == []


def test_an_opening_that_reached_nobody_is_not_said_again(
    monitor, caplog, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(monitor)
    caplog.clear()

    with django_capture_on_commit_callbacks(execute=True):
        assert alerting.queue_alert(incident, Alert.Kind.OPENED) is None
        alerting.notify_alert(Alert.objects.get(incident=incident))
        incident_rules.resolve_incident(incident)

    assert not_routed(caplog) == []


def test_an_opening_rolled_back_is_no_warning(monitor, caplog):
    with pytest.raises(RuntimeError), transaction.atomic():
        incident_rules.open_incident_for(monitor)
        raise RuntimeError("the check's transaction fails")

    assert not_routed(caplog) == []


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
    assert verifies(request, secret_of(general))
    assert request.headers["webhook-id"] == str(delivery.public_id)
    assert request.headers["User-Agent"] == "Pulse-Webhook"
    body = json.loads(request.content)
    assert (body["event"], body["incident_state"]) == ("incident.opened", "open")
    assert body["resolved_at"] is None and body["downtime_seconds"] is None


def test_an_alert_fails_with_another_organizations_secret(
    globex, incident, general, receiver, send
):
    with globex:
        theirs = secret_of(webhook("general", HOST, secret="whsec_globex"))

    send(*deliveries_of(opened(incident)))

    (request,) = receiver.to(HOST)
    assert verifies(request, secret_of(general))
    assert not verifies(request, theirs)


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
    assert alert.notification is not None
    assert json.loads(request.content) == {
        "version": 1,
        "event_id": str(alert.notification.public_id),
        "event": "incident.resolved",
        "organization_id": str(acme.public_id),
        "organization": "acme",
        "occurred_at": resolved_at.isoformat(),
        "delivery_id": str(ending.public_id),
        "attempt": 1,
        "alert_id": alert.pk,
        "monitor": incident.monitor.name,
        "monitor_id": incident.monitor.pk,
        "incident_id": incident.pk,
        "incident_kind": "availability",
        "cause": "timeout",
        "opened_at": incident.opened_at.isoformat(),
        "resolved_at": resolved_at.isoformat(),
        "downtime_seconds": 74,
        "closed_reason": "recovered",
        "incident_state": "resolved",
        "fallback": False,
    }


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
        f"[acme] {incident.monitor.name} was down from 10:00 to 10:05 UTC (5 min). "
        f"Incident {incident.pk} is over. Sent 15 minutes after the event."
    )
    assert Delivery.objects.filter(destination=slack).count() == 2


def test_a_late_opening_and_its_late_ending_each_say_which_one_they_are(
    acme, incident, receiver, send, clock, mail_on
):
    """Opened 10:00, recovered 10:05, both first sent at 10:15."""
    slack_destination()
    email_destination()
    opened(incident)
    incident_rules.resolve_incident(incident, now=START + timedelta(minutes=5))
    clock.to(START + timedelta(minutes=15))

    for delivery in Delivery.objects.order_by("sequence", "pk"):
        send(delivery)

    name, number = incident.monitor.name, incident.pk
    down, up = django_mail.outbox
    assert down.subject == f"[Pulse] acme: {name} was down from 10:00 to 10:05 UTC"
    assert up.subject == f"[Pulse] acme: {name} recovered at 10:05 UTC"
    assert "Lasted: 5 min" in up.body
    lines = [json.loads(r.content)["text"] for r in receiver.to("hooks.slack.com")]
    assert lines == [
        f"[acme] {name} was down from 10:00 to 10:05 UTC (5 min). Incident {number} "
        "is over. Sent 15 minutes after the event.",
        f"[acme] {name} recovered at 10:05 UTC. It was down from 10:00 to 10:05 UTC "
        f"(5 min). Incident {number}. Sent 10 minutes after the event.",
    ]


def test_a_late_ending_does_not_say_up_while_the_monitor_is_down_again(
    acme, incident, receiver, send, clock
):
    slack_destination()
    opened(incident)
    send(Delivery.objects.get())
    incident_rules.resolve_incident(incident, now=START + timedelta(minutes=5))
    opened(
        Incident.objects.create(
            monitor=incident.monitor,
            cause="timeout",
            opened_at=START + timedelta(minutes=9),
        )
    )
    clock.to(START + timedelta(minutes=15))

    send(Delivery.objects.get(sequence=2))

    late = json.loads(receiver.to("hooks.slack.com")[-1].content)["text"]
    assert "recovered at 10:05 UTC" in late
    assert "is up" not in late


def test_a_late_message_about_another_day_gives_the_dates(
    acme, incident, receiver, send, clock, mail_on
):
    """Down from 10:00 to 10:05 the next day, sent an hour later."""
    email_destination()
    opened(incident)
    ended = START + timedelta(days=1, minutes=5)
    incident_rules.resolve_incident(incident, now=ended)
    clock.to(ended + timedelta(hours=1))

    for delivery in Delivery.objects.order_by("sequence"):
        send(delivery)

    span = "from 2026-12-14 10:00 to 2026-12-15 10:05 UTC"
    down, up = django_mail.outbox
    name = incident.monitor.name
    assert down.subject == f"[Pulse] acme: {name} was down {span}"
    assert f"It was down {span} (1445 min)." in up.body


def test_a_late_message_about_slow_answers_says_slow(
    acme, monitor, receiver, send, clock, mail_on
):
    email_destination()
    incident = Incident.objects.create(
        monitor=monitor, kind="latency", cause="slow", opened_at=START
    )
    opened(incident)
    incident_rules.resolve_incident(incident, now=START + timedelta(minutes=5))
    clock.to(START + timedelta(minutes=15))

    for delivery in Delivery.objects.order_by("sequence"):
        send(delivery)

    slow, normal = (
        m.subject.removeprefix("[Pulse] acme: ") for m in django_mail.outbox
    )
    assert slow == f"{monitor.name} was slow from 10:00 to 10:05 UTC"
    assert normal == f"{monitor.name} was back to normal at 10:05 UTC"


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


@pytest.mark.parametrize("removed_meanwhile", [False, True])
def test_the_closed_alert_names_who_deleted_the_monitor(
    acme, monitor, receiver, send, clock, removed_meanwhile
):
    slack_destination()
    incident = Incident.objects.create(
        monitor=monitor, cause="timeout", opened_at=START
    )
    opened(incident)
    send(Delivery.objects.get())
    owner = membership_of(default_owner())
    actor = Actor.of(owner, SecondFactor.PROVEN)
    if removed_meanwhile:
        Membership.objects.filter(pk=owner.pk).update(
            removed_at=timezone.now(), user=None, former_user=default_owner()
        )

    services.delete_monitor(actor, monitor)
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
