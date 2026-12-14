"""The open-incident rule is per (monitor, kind), and Pulse knows two kinds."""

import pytest
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone

from monitors.errors import IncidentAlreadyOpen
from monitors.incident_rules import open_incident_for, resolve_incident
from monitors.models import Incident
from monitors.serializers import IncidentSerializer

pytestmark = pytest.mark.django_db


def test_the_same_kind_cannot_be_open_twice(monitor):
    open_incident_for(monitor, kind=Incident.Kind.AVAILABILITY)

    with pytest.raises(IncidentAlreadyOpen) as exc_info:
        open_incident_for(monitor, kind=Incident.Kind.AVAILABILITY)

    assert exc_info.value.kind == Incident.Kind.AVAILABILITY


def test_open_incidents_of_different_kinds_coexist(monitor):
    """Schema test: the partial unique index covers (monitor, kind), not monitor alone."""
    open_incident_for(monitor, kind=Incident.Kind.AVAILABILITY)
    open_incident_for(monitor, kind=Incident.Kind.LATENCY)

    assert (
        Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).count() == 2
    )


def test_the_database_refuses_a_kind_it_does_not_know(monitor):
    with pytest.raises(IntegrityError, match="ck_incident_kind"):
        Incident.objects.create(monitor=monitor, kind="not-a-real-kind")


def test_the_database_refuses_a_reason_on_an_open_incident(monitor):
    with pytest.raises(IntegrityError, match="ck_incident_closed_reason"):
        Incident.objects.create(
            monitor=monitor, closed_reason=Incident.ClosedReason.RECOVERED
        )


def test_the_database_refuses_a_reason_it_does_not_know(monitor):
    with pytest.raises(IntegrityError, match="ck_incident_closed_reason"):
        Incident.objects.create(
            monitor=monitor, resolved_at=timezone.now(), closed_reason="forgotten"
        )


def test_an_incident_ended_without_a_reason_reads_as_recovered(monitor):
    """Written by the release before closed_reason: it only ever recovered."""
    incident = Incident.objects.create(monitor=monitor, resolved_at=timezone.now())

    assert incident.closed_reason is None
    assert incident.ending == Incident.ClosedReason.RECOVERED


def test_an_open_incident_has_no_ending(monitor):
    assert Incident.objects.create(monitor=monitor).ending is None


def test_unknown_kind_is_rejected_by_the_api(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    response = api.post(url, {"kind": "saturation"}, format="json")

    assert response.status_code == 400
    assert "kind" in response.json()
    assert not Incident.objects.filter(monitor=monitor).exists()


def test_a_request_cannot_set_the_closed_reason(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    response = api.post(
        url, {"kind": "latency", "closed_reason": "monitor_deleted"}, format="json"
    )

    assert response.status_code == 201
    assert response.json()["closed_reason"] is None
    assert Incident.objects.get().closed_reason is None


def test_an_incident_opened_by_hand_has_no_closed_reason(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    response = api.post(url, {"kind": "latency"}, format="json")

    assert response.status_code == 201
    assert response.json()["closed_reason"] is None


def test_the_incident_shape_says_recovered_with_or_without_a_stored_reason(monitor):
    """The shape the incidents route answers with. One recovered now, and one the
    previous release ended, writing no reason."""
    old = Incident.objects.create(monitor=monitor, resolved_at=timezone.now())
    new = open_incident_for(monitor, kind=Incident.Kind.LATENCY)
    resolve_incident(new)
    new.refresh_from_db()

    assert IncidentSerializer(old).data["closed_reason"] == "recovered"
    assert IncidentSerializer(new).data["closed_reason"] == "recovered"
    assert old.closed_reason is None


def test_each_kind_has_its_rule_in_evaluate_incidents():
    """Tripwire. Adding a kind means evaluate_incidents() must learn to detect it:
    it runs one rule per kind, availability on down checks and latency on degraded
    ones. Teach it the new kind's signal, then update this list."""
    assert Incident.Kind.values == ["availability", "latency"]
