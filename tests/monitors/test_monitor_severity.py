"""A monitor's severity through the API (docs/adr/0070): set by whoever may change the
monitor. What an incident keeps of it: test_alerts.py."""

import pytest

from accounts.models import User
from audit.models import AuditEvent
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db


def test_a_monitor_is_critical_unless_told_otherwise(api, monitor):
    body = {**MONITOR_PAYLOAD, "name": "erp"}

    plain = api.post("/monitors/", body, format="json")
    minor = api.post(
        "/monitors/", {**body, "name": "wiki", "severity": "info"}, format="json"
    )

    assert (plain.status_code, plain.json()["severity"]) == (201, "critical")
    assert (minor.status_code, minor.json()["severity"]) == (201, "info")
    listed = {m["name"]: m["severity"] for m in api.get("/monitors/").json()["results"]}
    assert (listed["erp"], listed["wiki"]) == ("critical", "info")


def test_a_team_member_sets_the_severity_and_the_change_is_recorded(acme):
    user = User.objects.create_user("bob@example.com")
    bob = membership_of(user, role=Membership.Role.MEMBER)
    monitor = create_monitor(
        bob, name="erp", team=create_team("ERP", {bob: TeamRole.MEMBER})
    )

    response = client_for(user).patch(
        f"/monitors/{monitor.pk}/", {"severity": "warning"}, format="json"
    )

    assert (response.status_code, response.json()["severity"]) == (200, "warning")
    entry = AuditEvent.objects.get(action="monitor.updated")
    assert entry.changes == {"severity": {"before": 30, "after": 20}}


def test_a_member_in_no_team_does_not_set_it(acme, monitor):
    user = User.objects.create_user("reader@example.com")
    membership_of(user, role=Membership.Role.MEMBER)
    reader = client_for(user)

    response = reader.patch(
        f"/monitors/{monitor.pk}/", {"severity": "info"}, format="json"
    )

    assert response.status_code == 403


@pytest.mark.parametrize("value", ["fatal", 30, None, "", "30", "INFO"])
def test_an_unknown_severity_is_a_400(api, monitor, value):
    response = api.patch(f"/monitors/{monitor.pk}/", {"severity": value}, format="json")

    assert (response.status_code, list(response.json())) == (400, ["severity"])
