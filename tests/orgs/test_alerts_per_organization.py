"""Each organization counts its alerts from 1, so a receiver tells two alerts apart
by organization and alert id: every payload names its organization."""

import json

import httpx
import pytest

from monitors import clients, tasks
from monitors.models import Alert, Incident
from orgs import services as orgs
from orgs.models import Organization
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

    assert [(body["organization"], body["alert_id"]) for body in received] == [
        ("acme", 1),
        ("acme", 2),
        ("globex", 1),
        ("globex", 2),
    ]


def test_a_slug_with_a_hyphen_is_in_the_payload_as_it_is(received):
    org = orgs.create_organization("Acme EU", "acme-eu")
    assert org.schema_name == "org_acme_eu"
    alert = alert_in(org, 1)

    as_the_worker(tasks.send_alert, org.schema_name, alert.pk)

    assert [body["organization"] for body in received] == ["acme-eu"]
