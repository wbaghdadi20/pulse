"""The open-incident rule is per (monitor, kind), and Pulse knows two kinds."""

import pytest
from django.db import IntegrityError
from django.urls import reverse

from monitors.errors import IncidentAlreadyOpen
from monitors.incident_rules import open_incident_for
from monitors.models import Incident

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


def test_unknown_kind_is_rejected_by_the_api(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    response = api.post(url, {"kind": "saturation"}, format="json")

    assert response.status_code == 400
    assert "kind" in response.json()
    assert not Incident.objects.filter(monitor=monitor).exists()


def test_each_kind_has_its_rule_in_evaluate_incidents():
    """Tripwire. Adding a kind means evaluate_incidents() must learn to detect it:
    it runs one rule per kind, availability on down checks and latency on degraded
    ones. Teach it the new kind's signal, then update this list."""
    assert Incident.Kind.values == ["availability", "latency"]
