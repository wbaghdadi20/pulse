"""Each organization counts its alerts from 1, so a receiver tells two alerts apart
by organization_id and alert_id: every payload names its organization, by its public
id and, for people, its slug."""

import json

import httpx
import pytest

from monitors import alerting, clients, tasks
from monitors.models import Alert, Incident
from orgs import services as orgs
from orgs.models import Organization
from orgs.tenancy import identity_of, logged_as
from tests.conftest import as_the_worker, create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


@pytest.fixture
def received(monkeypatch) -> list[dict[str, object]]:
    """The bodies the receiver got."""
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200)

    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(transport=httpx.MockTransport(answer)),
    )
    return bodies


def alert_in(org: Organization, alert_id: int) -> Alert:
    with org:
        monitor = create_monitor(None, name=f"m{alert_id}")
        incident = Incident.objects.create(monitor=monitor)
        return Alert.objects.create(id=alert_id, incident=incident, kind="opened")


def test_alerts_with_equal_ids_in_acme_and_globex_say_which_is_which(
    acme, globex, received
):
    for org in (acme, globex):
        for alert_id in (1, 2):
            alert_in(org, alert_id)
            as_the_worker(tasks.send_alert, org.schema_name, alert_id)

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

    as_the_worker(tasks.send_alert, org.schema_name, alert.pk)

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

    as_the_worker(tasks.send_alert, acme.schema_name, alert.pk)

    (body,) = received
    assert acme.schema_name not in json.dumps(body)
    named = {value for key, value in body.items() if key.startswith("organization")}
    assert named == {str(acme.public_id), "acme"}
