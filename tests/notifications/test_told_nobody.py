"""An opening whose every delivery ends untried is one WARNING, whichever way and in
whichever order they end (docs/adr/0054). One with no delivery at all:
tests/monitors/test_alerts.py."""

import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection, transaction

from accounts.models import User
from monitors import alerting, incident_rules, routing
from monitors.models import Alert
from notifications import deliveries, services
from notifications.models import (
    Delivery,
    DeliveryStatus,
    Destination,
    Notification,
    Reason,
)
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from tests.conftest import create_destination, create_monitor, membership_of
from tests.teams.test_team_delete_race import while_the_first_holds

EMAIL = "told-nobody-admin@example.com"


@pytest.fixture
def actor(committed) -> Iterator[Actor]:
    user = User.objects.create_user(EMAIL)
    try:
        yield Actor.of(
            membership_of(user, role=Membership.Role.ADMIN), SecondFactor.PROVEN
        )
    finally:
        Membership.objects.filter(user=user).delete()
        user.delete()


def opening(*destinations: Destination, occurred_at: datetime | None = None) -> Any:
    return services.notify(
        kind="incident.opened",
        payload={},
        destination_ids=[destination.pk for destination in destinations],
        dedup_key="alert:1",
        ordering_key="incident:1",
        group_key="monitor:1",
        closes=False,
        occurred_at=occurred_at or datetime.now(UTC),
    )


def switch_off(actor: Actor, destination: Destination) -> None:
    services.change_destination(
        actor, destination.pk, {"status": "inactive"}, recent_password=True
    )


def said(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.getMessage().startswith("notification_reached_nobody")
    ]


def field(line: logging.LogRecord, name: str) -> Any:
    return getattr(line, name)


def on_another_connection(org: Organization, work: Callable[[], Any]) -> None:
    failed: list[Exception] = []

    def run() -> None:
        try:
            with org:
                work()
        except Exception as exc:
            failed.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "it waited"
    assert not failed, failed


def test_the_last_destination_switched_off_before_the_send_is_one_warning(
    committed, actor, published, caplog
):
    destination = create_destination()
    notification = opening(destination)

    switch_off(actor, destination)

    (line,) = said(caplog)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == (
        f"notification_reached_nobody: {notification.pk} (incident.opened), "
        "destination_inactive"
    )
    fields = ("notification", "kind", "ordering_key", "group_key", "reason")
    assert [field(line, name) for name in fields] == [
        notification.pk,
        "incident.opened",
        "incident:1",
        "monitor:1",
        "destination_inactive",
    ]


def test_switched_off_between_routing_and_the_insert_it_is_said_at_the_claim(
    committed, actor, published, caplog, monkeypatch
):
    destination = create_destination()
    monitor = create_monitor(None)
    routed = routing.destinations_for

    def then_switched_off(incident: Any) -> list[int]:
        found = routed(incident)
        on_another_connection(committed, lambda: switch_off(actor, destination))
        return found

    monkeypatch.setattr(routing, "destinations_for", then_switched_off)
    incident_rules.open_incident_for(monitor)
    delivery = Delivery.objects.get()
    assert delivery.status == DeliveryStatus.PENDING
    assert said(caplog) == []

    deliveries.claim(committed, delivery.pk)

    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SKIPPED
    (line,) = said(caplog)
    alert = Alert.objects.get()
    assert field(line, "notification") == alert.notification_id
    assert field(line, "group_key") == alerting.group_key_for_monitor(monitor.pk)


def test_two_destinations_one_switched_off_and_one_deleted_is_said_with_the_last(
    committed, actor, published, caplog
):
    first, last = create_destination("first"), create_destination("last")
    opening(first, last)

    switch_off(actor, first)
    assert said(caplog) == []

    services.delete_destination(actor, last.pk, confirm=True)
    (line,) = said(caplog)
    assert field(line, "reason") == "destination_deleted"


def test_both_switched_off_at_once_on_two_connections_is_one_warning(
    committed, actor, published, caplog
):
    first, last = create_destination("first"), create_destination("last")
    opening(first, last)

    def other() -> None:
        with committed:
            switch_off(actor, last)

    while_the_first_holds(lambda: switch_off(actor, first), other)

    assert len(said(caplog)) == 1


def test_an_opening_too_old_to_send_is_said(committed, published, caplog):
    opening(create_destination(), occurred_at=datetime.now(UTC) - timedelta(days=30))

    deliveries.claim(committed, Delivery.objects.get().pk)

    (line,) = said(caplog)
    assert field(line, "reason") == "not_sent_in_time"


def test_one_already_tried_is_not_said(committed, actor, published, caplog):
    """Its attempt has lines of its own, and its receiver may have it."""
    destination = create_destination()
    opening(destination)
    Delivery.objects.update(attempts=1)

    switch_off(actor, destination)

    assert Delivery.objects.get().status == DeliveryStatus.SKIPPED
    assert said(caplog) == []


def test_an_ending_nobody_is_sent_is_not_said(committed, actor, published, caplog):
    destination = create_destination()
    opening(destination)
    Notification.objects.update(closes=True)

    switch_off(actor, destination)

    assert said(caplog) == []


def test_a_deleted_monitors_opening_is_not_said(committed, published, caplog):
    """Whoever deleted it asked for that."""
    opening(create_destination())

    with transaction.atomic():
        deliveries.skip_pending(Delivery.objects.all(), Reason.MONITOR_DELETED)

    assert said(caplog) == []


def test_switched_off_between_the_claim_and_the_request_it_is_said_once(
    committed, actor, published, caplog, receiver
):
    destination = create_destination()
    incident_rules.open_incident_for(create_monitor(None))
    claimed = deliveries.claim(committed, Delivery.objects.get().pk)
    assert isinstance(claimed, deliveries.Claimed)

    on_another_connection(committed, lambda: switch_off(actor, destination))
    assert said(caplog) == []
    assert deliveries.attempt(claimed) is None

    assert receiver.requests == []
    (line,) = said(caplog)
    assert field(line, "notification") == Notification.objects.get().pk
    assert field(line, "reason") == "destination_inactive"
