"""Each organization counts its alerts from 1, so a receiver tells two alerts apart
by organization_id and alert_id: every payload names its organization, by its public
id and, for people, its slug. Each delivery is sent by the worker in its own schema."""

import json

import httpx
import pytest
from django.core import mail as django_mail

from monitors import alerting, incident_rules
from monitors.models import Alert, Incident
from notifications import tasks
from notifications.models import Delivery, Destination
from orgs import services as orgs
from orgs.models import Organization
from orgs.tenancy import identity_of, logged_as
from tests.conftest import as_the_worker, create_destination, create_monitor
from tests.notifications import conftest as deliveries
from tests.notifications.test_channels import email_destination, slack_destination

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

receiver = deliveries.receiver
mail_on = deliveries.mail_on


@pytest.fixture
def received(receiver) -> list[dict[str, object]]:
    """The bodies the receiver got."""
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200)

    receiver.answer("hooks.example.com", answer)
    return bodies


def alert_in(org: Organization, alert_id: int) -> Alert:
    """An "opened" with this id, notified to the organization's webhook."""
    with org:
        if not Destination.objects.exists():
            create_destination()
        monitor = create_monitor(None, name=f"m{alert_id}")
        incident = Incident.objects.create(monitor=monitor)
        alert = Alert.objects.create(id=alert_id, incident=incident, kind="opened")
        alerting.notify_alert(alert)
        return alert


def send_as_the_worker(org: Organization, alert: Alert) -> None:
    with org:
        (delivery_id,) = Delivery.objects.filter(
            notification=alert.notification
        ).values_list("pk", flat=True)
    as_the_worker(tasks.send_delivery, org.schema_name, delivery_id)


def test_alerts_with_equal_ids_in_acme_and_globex_say_which_is_which(
    acme, globex, received
):
    for org in (acme, globex):
        for alert_id in (1, 2):
            send_as_the_worker(org, alert_in(org, alert_id))

    named = [
        (body["organization_id"], body["organization"], body["alert_id"])
        for body in received
    ]
    assert named == [
        (str(acme.public_id), "acme", 1),
        (str(acme.public_id), "acme", 2),
        (str(globex.public_id), "globex", 1),
        (str(globex.public_id), "globex", 2),
    ]


def test_a_slug_with_a_hyphen_is_in_the_payload_as_it_is(received):
    org = orgs.create_organization("Acme EU", "acme-eu", by="test")
    alert = alert_in(org, 1)

    send_as_the_worker(org, alert)

    assert [(b["organization_id"], b["organization"]) for b in received] == [
        (str(org.public_id), "acme-eu")
    ]


def test_a_payload_is_never_built_for_another_organization_than_the_schemas(
    acme, globex
):
    """As if a caller entered acme's schema with globex's identity still set."""
    alert = alert_in(acme, 1)

    with acme, logged_as(identity_of(globex)), pytest.raises(RuntimeError):
        alerting.payload_for(alert)


def test_no_payload_carries_the_integer_id_or_the_schema(acme, received):
    alert = alert_in(acme, 1)

    send_as_the_worker(acme, alert)

    (body,) = received
    assert acme.schema_name not in json.dumps(body)
    named = {value for key, value in body.items() if key.startswith("organization")}
    assert named == {str(acme.public_id), "acme"}


def test_each_organizations_receivers_get_only_its_own_incidents(
    acme, globex, receiver, mail_on
):
    """Acme alerts a webhook and Slack, Globex a mailbox; both open an incident."""
    with acme:
        create_destination("Acme hook", "https://hooks.acme.test/T0/abc123")
        slack_destination()
        acme_incident = incident_rules.open_incident_for(create_monitor(None))
    with globex:
        email_destination("oncall@globex.test")
        globex_incident = incident_rules.open_incident_for(create_monitor(None))

    for org in (acme, globex):
        with org:
            pending = list(Delivery.objects.order_by("pk").values_list("pk", flat=True))
        for delivery_id in pending:
            as_the_worker(tasks.send_delivery, org.schema_name, delivery_id)

    (hook,) = receiver.to("hooks.acme.test")
    body = json.loads(hook.content)
    assert (body["organization"], body["incident_id"]) == ("acme", acme_incident.pk)
    (slack,) = receiver.to("hooks.slack.com")
    assert json.loads(slack.content)["text"].startswith("[acme] ")
    assert len(receiver.requests) == 2
    (mailed,) = django_mail.outbox
    assert mailed.to == ["oncall@globex.test"]
    assert mailed.subject.startswith("[Pulse] globex: ")
    assert f"Incident {globex_incident.pk}" in mailed.body
