"""A monitor deleted while something else changes it, on two connections, in each
order. The first holds its locks until the second waits for one of them; the rows
are committed for the other connection to see them, so there is no test
transaction: the fixtures clean up."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from accounts.models import User
from monitors import alerting, incident_rules, services
from monitors.errors import MonitorNotFound
from monitors.models import Alert, Incident, Monitor
from notifications import deliveries
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from tests.conftest import (
    client_for,
    contact_problems,
    create_destination,
    create_monitor,
    delete_with_events,
    membership_of,
)
from tests.teams.test_team_delete_race import while_the_first_holds

EMAIL = "race-deleter@example.com"


@dataclass(frozen=True)
class Scene:
    org: Organization
    owner: Membership
    monitor: Monitor

    def delete(self) -> None:
        services.delete_monitor(Actor.of(self.owner, SecondFactor.PROVEN), self.monitor)

    def in_org(self, act: Callable[[], Any]) -> Callable[[], Any]:
        """`act` on the other connection, in this organization's schema."""

        def run() -> Any:
            with self.org:
                return act()

        return run


@pytest.fixture
def scene(committed, published) -> Iterator[Scene]:
    user = User.objects.create_user(EMAIL)
    try:
        owner = membership_of(user, role=Membership.Role.OWNER)
        create_destination("on-call")
        yield Scene(committed, owner, create_monitor(owner, name="erp-login"))
        assert contact_problems() == []
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


def delivery_of(alert: Alert) -> Delivery:
    return Delivery.objects.get(notification__alerts=alert)


def closing_alerts() -> list[str]:
    return list(
        Alert.objects.filter(kind=Alert.Kind.CLOSED).values_list("kind", flat=True)
    )


def no_open_incident(monitor: Monitor) -> bool:
    return not Incident.objects.filter(
        monitor=monitor, resolved_at__isnull=True
    ).exists()


# --- a check opening an incident --------------------------------------------------


def test_an_incident_opening_first_is_closed_by_the_deletion(scene):
    def open_one() -> None:
        incident_rules.open_incident_for(scene.monitor)

    while_the_first_holds(open_one, scene.in_org(scene.delete))

    incident = Incident.objects.get(monitor=scene.monitor)
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    # Its "opened" was never tried: skipped, and no destination is owed its "closed".
    opening = delivery_of(Alert.objects.get(incident=incident, kind=Alert.Kind.OPENED))
    assert (opening.status, opening.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.MONITOR_DELETED,
    )
    assert not Delivery.objects.filter(notification__closes=True).exists()


def test_an_incident_opening_after_the_deletion_opens_nothing(scene):
    def open_one() -> str:
        try:
            incident_rules.open_incident_for(scene.monitor)
        except MonitorNotFound:
            return "not found"
        return "opened"

    assert while_the_first_holds(scene.delete, scene.in_org(open_one)) == "not found"

    assert not Incident.objects.exists()
    assert not Alert.objects.exists()


# --- a check resolving the open incident ------------------------------------------


@pytest.fixture
def open_incident(scene) -> Incident:
    """Its "opened" sent to the destination."""
    incident = Incident.objects.create(monitor=scene.monitor, cause="down")
    alert = alerting.queue_alert(incident, Alert.Kind.OPENED)
    assert alert is not None
    Delivery.objects.filter(notification__alerts=alert).update(
        status=DeliveryStatus.SENT, sent_at=timezone.now(), attempts=1
    )
    return incident


def test_a_recovery_first_leaves_nothing_for_the_deletion_to_close(
    scene, open_incident
):
    def recover() -> None:
        incident_rules.resolve_incident(Incident.objects.get(pk=open_incident.pk))

    while_the_first_holds(recover, scene.in_org(scene.delete))

    open_incident.refresh_from_db()
    assert open_incident.closed_reason == Incident.ClosedReason.RECOVERED
    kinds = set(Alert.objects.values_list("kind", flat=True))
    assert kinds == {Alert.Kind.OPENED, Alert.Kind.RESOLVED}


def test_a_deletion_first_leaves_nothing_for_the_recovery_to_resolve(
    scene, open_incident
):
    stale = Incident.objects.get(pk=open_incident.pk)

    def recover() -> None:
        incident_rules.resolve_incident(stale)

    while_the_first_holds(scene.delete, scene.in_org(recover))

    open_incident.refresh_from_db()
    assert open_incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    kinds = set(Alert.objects.values_list("kind", flat=True))
    assert kinds == {Alert.Kind.OPENED, Alert.Kind.CLOSED}
    assert no_open_incident(scene.monitor)


def test_two_recoveries_end_the_incident_once_with_the_first_time(scene, open_incident):
    first_end = timezone.now() - timedelta(minutes=2)
    stale = Incident.objects.get(pk=open_incident.pk)

    def recover_first() -> None:
        incident_rules.resolve_incident(stale, now=first_end)

    def recover_again() -> None:
        incident_rules.resolve_incident(Incident.objects.get(pk=open_incident.pk))

    while_the_first_holds(recover_first, scene.in_org(recover_again))

    open_incident.refresh_from_db()
    assert open_incident.resolved_at == first_end
    assert open_incident.closed_reason == Incident.ClosedReason.RECOVERED
    resolved = Alert.objects.filter(kind=Alert.Kind.RESOLVED)
    assert resolved.count() == 1


# --- the "opened" delivery being claimed ------------------------------------------


@pytest.fixture
def pending_opened(scene) -> Alert:
    incident = Incident.objects.create(monitor=scene.monitor, cause="down")
    alert = alerting.queue_alert(incident, Alert.Kind.OPENED)
    assert alert is not None
    return alert


def test_an_attempt_claimed_first_is_owed_its_closing(scene, pending_opened):
    opening = delivery_of(pending_opened)

    def claim() -> None:
        claimed = deliveries.claim(scene.org, opening.pk)
        assert isinstance(claimed, deliveries.Claimed)

    while_the_first_holds(claim, scene.in_org(scene.delete))

    opening.refresh_from_db()
    assert (opening.status, opening.attempts) == (DeliveryStatus.SENDING, 1)
    assert closing_alerts() == [Alert.Kind.CLOSED]
    (closing,) = Delivery.objects.filter(notification__closes=True)
    assert closing.destination_id == opening.destination_id


def test_an_attempt_after_the_deletion_sends_nothing(scene, pending_opened):
    opening = delivery_of(pending_opened)

    def claim() -> deliveries.Claimed | deliveries.Refused:
        return deliveries.claim(scene.org, opening.pk)

    refused = while_the_first_holds(scene.delete, scene.in_org(claim))

    assert refused == deliveries.Refused.ENDED
    opening.refresh_from_db()
    assert (opening.status, opening.attempts) == (DeliveryStatus.SKIPPED, 0)
    assert not Delivery.objects.filter(notification__closes=True).exists()
    assert Destination.objects.count() == 1


# --- a change of the monitor ------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("patch", "", {"name": "renamed"}),
        ("put", "team/", {"team_id": None}),
        ("delete", "contact/", None),
        ("delete", "", None),
    ],
)
def test_a_change_waiting_on_the_deletion_is_a_404(scene, method, path, body):
    assert scene.owner.user
    client = client_for(scene.owner.user)

    def change() -> Any:
        url = f"/monitors/{scene.monitor.pk}/{path}"
        return getattr(client, method)(url, body, format="json")

    assert while_the_first_holds(scene.delete, change).status_code == 404
    assert Monitor.all_objects.get(pk=scene.monitor.pk).name == "erp-login"
