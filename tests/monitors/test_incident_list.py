"""GET /t/<slug>/monitors/<id>/incidents/ and .../incidents/<incident id>/: a monitor's
incidents, newest first, and one with its alerts. Every member and key that reads the
monitor reads them."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from monitors import alerting, incident_rules
from monitors.models import Alert, Incident, Monitor
from notifications.models import Delivery
from orgs.models import Membership
from tests.conftest import (
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    mark_deleted,
)
from tests.notifications.conftest import webhook
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

OPENED = datetime(2026, 12, 14, 3, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
EVIDENCE = incident_rules.Evidence(
    cause="3 failed checks in a row",
    pattern="outage",
    recovery_passes=2,
    first_failed_at=OPENED - 2 * MINUTE,
    error_type="wrong_status",
    status_code=503,
    fail_threshold=3,
    interval_s=60,
)


def ended(monitor: Monitor, cause: str = "timeout", **fields: Any) -> Incident:
    """Ended, so that a monitor may have several."""
    given = {"opened_at": OPENED, "resolved_at": OPENED + 5 * MINUTE, **fields}
    return Incident.objects.create(monitor=monitor, cause=cause, **given)


def listed(client, monitor: Monitor, **query: Any) -> dict[str, Any]:
    response = client.get(f"/monitors/{monitor.pk}/incidents/", query)
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def detail(client, incident: Incident) -> dict[str, Any]:
    response = client.get(
        f"/monitors/{incident.monitor_id}/incidents/{incident.pk}/",
    )
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def test_an_incident_pulse_opened_is_listed_with_its_evidence(api, monitor):
    incident = incident_rules.open_incident_for(
        monitor, opened_at=OPENED, evidence=EVIDENCE
    )
    incident_rules.resolve_incident(incident, OPENED + 10 * MINUTE)

    assert listed(api, monitor) == {
        "next": None,
        "results": [
            {
                "id": incident.pk,
                "monitor": monitor.pk,
                "kind": "availability",
                "opened_at": "2026-12-14T03:12:00Z",
                "resolved_at": "2026-12-14T03:22:00Z",
                "closed_reason": "recovered",
                "cause": "3 failed checks in a row",
                "opened_by_hand": False,
                "pattern": "outage",
                "recovery_passes": 2,
                "first_failed_at": "2026-12-14T03:10:00Z",
                "error_type": "wrong_status",
                "status_code": 503,
                "fail_threshold": 3,
                "interval_s": 60,
            }
        ],
    }


def test_an_incident_opened_by_hand_says_so(api, monitor):
    created = api.post(
        f"/monitors/{monitor.pk}/incidents/", {"cause": "planned"}, format="json"
    ).json()

    (item,) = listed(api, monitor)["results"]

    assert item == created
    assert (item["opened_by_hand"], item["pattern"]) == (True, None)


def test_whether_v0_2_0_opened_it_by_hand_is_not_known(api, monitor):
    """It stored neither a pattern nor the passes that end it."""
    ended(monitor)

    (item,) = listed(api, monitor)["results"]

    assert item["opened_by_hand"] is None


def test_incidents_come_newest_first_in_pages(api, monitor):
    made = [ended(monitor, f"cause {n}").pk for n in range(5)]

    first = listed(api, monitor, limit=2)
    second = api.get(first["next"]).json()
    third = api.get(second["next"]).json()

    pages = [first, second, third]
    assert [[i["id"] for i in page["results"]] for page in pages] == [
        [made[4], made[3]],
        [made[2], made[1]],
        [made[0]],
    ]
    assert third["next"] is None


def test_an_incident_opened_between_two_pages_moves_neither(api, monitor):
    made = [ended(monitor).pk for _ in range(3)]
    first = listed(api, monitor, limit=2)
    ended(monitor)

    second = api.get(first["next"]).json()

    assert [i["id"] for i in second["results"]] == [made[0]]


def test_a_bad_page_is_refused(api, monitor):
    response = api.get(f"/monitors/{monitor.pk}/incidents/?before=x")

    assert response.status_code == 400
    assert set(response.json()) == {"before"}


def test_open_incidents_can_be_asked_for_alone(api, monitor):
    ended(monitor)
    still = [
        Incident.objects.create(monitor=monitor, kind=kind)
        for kind in Incident.Kind.values
    ]

    asked = listed(api, monitor, open="true")["results"]

    assert [i["id"] for i in asked] == [still[1].pk, still[0].pk]


def test_the_next_page_keeps_the_filter(api, monitor):
    ended(monitor)
    oldest = Incident.objects.create(monitor=monitor)
    ended(monitor)
    Incident.objects.create(monitor=monitor, kind=Incident.Kind.LATENCY)

    first = listed(api, monitor, open="true", limit=1)
    second = api.get(first["next"]).json()

    assert [i["id"] for i in second["results"]] == [oldest.pk]
    assert second["next"] is None


@pytest.mark.parametrize("value", ["", "yes", "false"])
def test_an_open_that_is_not_true_is_refused(api, monitor, value):
    response = api.get(f"/monitors/{monitor.pk}/incidents/?open={value}")

    assert response.status_code == 400
    assert response.json() == {"open": [f'"{value}" is not a valid choice.']}


def test_a_detail_adds_what_its_alerts_came_to_by_id(api, monitor):
    destination = webhook("On-call", "hooks.acme.test")
    incident = incident_rules.open_incident_for(
        monitor, opened_at=OPENED, evidence=EVIDENCE
    )
    incident_rules.resolve_incident(incident, OPENED + 10 * MINUTE)
    opening, resolving = Alert.objects.filter(incident=incident).order_by("pk")
    told = [
        Delivery.objects.get(notification=alert.notification)
        for alert in (opening, resolving)
    ]

    answer = detail(api, incident)

    (item,) = listed(api, monitor)["results"]
    assert {name: answer[name] for name in item} == item
    assert set(answer) - set(item) == {"unobserved_minutes", "alerts"}
    assert answer["alerts"] == [
        {
            "id": alert.pk,
            "kind": kind,
            "created_at": answer["alerts"][n]["created_at"],
            "routed": True,
            "deliveries": [{"id": delivery.pk, "status": "pending"}],
        }
        for n, (alert, kind, delivery) in enumerate(
            [(opening, "opened", told[0]), (resolving, "resolved", told[1])]
        )
    ]
    assert destination.name not in str(answer), "by reference: the rest is in /alerts/"


def test_an_alert_that_reached_nobody_and_one_from_before_deliveries(api, monitor):
    unrouted, earlier = ended(monitor), ended(monitor)
    alerting.queue_alert(unrouted, Alert.Kind.OPENED)
    Alert.objects.create(incident=earlier, kind=Alert.Kind.OPENED)

    said = [
        (alert["routed"], alert["deliveries"])
        for incident in (unrouted, earlier)
        for alert in detail(api, incident)["alerts"]
    ]

    assert said == [(False, []), (None, [])]


def test_an_incident_of_another_monitor_is_404(api, monitor):
    incident = ended(create_monitor(name="other"))

    response = api.get(f"/monitors/{monitor.pk}/incidents/{incident.pk}/")

    assert response.status_code == 404
    assert response.json() == {"detail": f"Incident {incident.pk} not found."}
    assert listed(api, monitor)["results"] == []


def test_a_member_of_no_team_and_every_key_read_what_the_owner_reads(api):
    team = create_team(name="payments")
    incident = ended(create_monitor(name="checkout", team=team))
    webhook("On-call", "hooks.acme.test")
    alerting.queue_alert(incident, Alert.Kind.OPENED)
    readers: list[APIClient] = [
        client_of(person("reader@acme.test", Membership.Role.MEMBER))
    ]
    for role in ("admin", "member"):
        _, secret = create_api_key(role)
        readers.append(client_with_key(secret))

    for reader in readers:
        assert listed(reader, incident.monitor) == listed(api, incident.monitor)
        assert detail(reader, incident) == detail(api, incident)


def paths(incident: Incident) -> list[str]:
    every = f"/monitors/{incident.monitor_id}/incidents/"
    return [every, f"{every}{incident.pk}/"]


def test_a_deleted_monitors_incidents_are_404_until_it_is_restored(api, monitor):
    incident = Incident.objects.create(monitor=monitor)
    assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204

    assert [api.get(path).status_code for path in paths(incident)] == [404, 404]

    assert api.post(f"/monitors/{monitor.pk}/restore/").status_code == 200
    assert detail(api, incident)["closed_reason"] == "monitor_deleted"


def test_a_purged_monitors_incidents_are_404(api, monitor):
    incident = ended(monitor)
    before = paths(incident)
    monitor.delete()

    assert [api.get(path).status_code for path in before] == [404, 404]


def test_another_organization_reads_none_of_them_whatever_the_ids(api, monitor, globex):
    ours = ended(monitor)
    with globex:
        theirs = ended(create_monitor(contact=None, name="theirs"), "their cause")
        both = Incident.objects.create(
            pk=ours.pk + 1_000_000, monitor=theirs.monitor, resolved_at=timezone.now()
        )

    for incident in (theirs, both):
        for path in paths(incident):
            answer = api.get(path)
            assert "their cause" not in answer.content.decode()
        mixed = f"/monitors/{monitor.pk}/incidents/{both.pk}/"
        assert api.get(mixed).status_code == 404
    assert [i["id"] for i in listed(api, monitor)["results"]] == [ours.pk]


def test_a_deleted_organizations_incidents_are_an_unknown_slugs_404(api, acme, monitor):
    incident = ended(monitor)
    mark_deleted(acme)

    for path in paths(incident):
        response = api.get(path)
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "Not found."},
        )


def queries(read) -> int:
    with CaptureQueriesContext(connection) as captured:
        read()
    return len(captured.captured_queries)


def test_a_page_reads_as_many_queries_as_one_incident(api, monitor):
    ended(monitor)
    one = queries(lambda: listed(api, monitor, limit=100))
    for n in range(30):
        ended(monitor, f"cause {n}")

    assert queries(lambda: listed(api, monitor, limit=100)) == one


def test_a_detail_reads_as_many_queries_with_ten_destinations_as_with_one(api, monitor):
    counts = []
    for destinations in (1, 9):
        for n in range(destinations):
            webhook(f"Hook {destinations} {n}", "hooks.acme.test")
        incident = ended(monitor)
        alerting.queue_alert(incident, Alert.Kind.OPENED)
        alerting.queue_alert(incident, Alert.Kind.RESOLVED)
        counts.append(queries(lambda incident=incident: detail(api, incident)))

    assert counts[0] == counts[1]
