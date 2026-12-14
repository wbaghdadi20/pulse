"""A monitor deleted while something else changes it, on two connections, in each
order. The first holds its locks until the second waits for one of them; the rows
are committed for the other connection to see them, so there is no test
transaction: the fixtures clean up."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.utils import timezone

from accounts.models import User
from monitors import clients, incident_rules, services, tasks
from monitors.errors import MonitorNotFound
from monitors.models import Alert, Incident, Monitor
from orgs.models import Membership, Organization
from orgs.policy import Actor
from tests.conftest import client_for, contact_problems, create_monitor, membership_of
from tests.teams.test_team_delete_race import while_the_first_holds

EMAIL = "race-deleter@example.com"


@dataclass(frozen=True)
class Scene:
    org: Organization
    owner: Membership
    monitor: Monitor

    def delete(self) -> None:
        services.delete_monitor(Actor.of(self.owner), self.monitor)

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
        yield Scene(committed, owner, create_monitor(owner, name="erp-login"))
        assert contact_problems() == []
    finally:
        Membership.objects.filter(user=user).delete()
        user.delete()


@pytest.fixture
def sent(monkeypatch) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def receive(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(transport=httpx.MockTransport(receive)),
    )
    return requests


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
    # Its "opened" was never tried: skipped, and nothing to close at the receiver.
    assert Alert.objects.get(incident=incident).status == Alert.Status.SKIPPED
    assert closing_alerts() == []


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
    incident = Incident.objects.create(monitor=scene.monitor, cause="down")
    Alert.objects.create(
        incident=incident, kind=Alert.Kind.OPENED, status=Alert.Status.SENT, attempts=1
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


# --- the "opened" alert being sent ------------------------------------------------


@pytest.fixture
def pending_opened(scene) -> Alert:
    incident = Incident.objects.create(monitor=scene.monitor, cause="down")
    return Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)


def test_an_attempt_counted_first_is_sent_and_then_closed(scene, pending_opened, sent):
    def send() -> None:
        tasks.send_alert(pending_opened.pk)

    while_the_first_holds(send, scene.in_org(scene.delete))

    pending_opened.refresh_from_db()
    assert (pending_opened.status, pending_opened.attempts) == (Alert.Status.SENT, 1)
    assert len(sent) == 1
    assert closing_alerts() == [Alert.Kind.CLOSED]


def test_an_attempt_after_the_deletion_sends_nothing(scene, pending_opened, sent):
    def send() -> None:
        tasks.send_alert(pending_opened.pk)

    while_the_first_holds(scene.delete, scene.in_org(send))

    pending_opened.refresh_from_db()
    assert (pending_opened.status, pending_opened.attempts) == (Alert.Status.SKIPPED, 0)
    assert sent == []
    assert closing_alerts() == []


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
