"""PUT /monitors/<id>/team/: the owner and admins move a monitor into a team, or to
organization level, and nothing but its team changes. Each role against the route:
tests/orgs/test_route_actions.py; a monitor moved into a team being deleted:
tests/teams/test_team_delete_race.py."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User
from monitors import incident_rules, services
from monitors.models import Alert, Check, CheckHour, Incident, Monitor
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import client_for, create_monitor, create_team, membership_of

pytestmark = pytest.mark.django_db

UNKNOWN = {"team_id": ["No team of this organization has this id."]}
REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}


def client_of(email: str, role: Membership.Role = Membership.Role.MEMBER):
    user = User.objects.create_user(email)
    membership_of(user, role=role)
    return client_for(user)


def move(client, monitor: Monitor, team_id: int | None):
    return client.put(
        f"/monitors/{monitor.pk}/team/", {"team_id": team_id}, format="json"
    )


@pytest.fixture
def admin(acme):
    return client_of("admin@example.com", Membership.Role.ADMIN)


def test_an_admin_moves_a_monitor_into_a_team_and_back(admin, team):
    monitor = create_monitor(name="erp-login")

    into = move(admin, monitor, team.pk)
    assert into.status_code == 200
    assert into.json()["team"] == {"id": team.pk, "name": "ERP"}
    assert Monitor.objects.get(pk=monitor.pk).team == team

    back = move(admin, monitor, None)
    assert (back.status_code, back.json()["team"]) == (200, None)
    assert Monitor.objects.get(pk=monitor.pk).team is None


def test_from_one_team_to_another(api, team):
    payroll = create_team("Payroll")
    monitor = create_monitor(team=team)

    assert move(api, monitor, payroll.pk).json()["team"]["name"] == "Payroll"
    assert Monitor.objects.get(pk=monitor.pk).team == payroll


def test_the_answer_is_the_monitor_as_a_read_shows_it(api, team, fake_check):
    monitor = create_monitor(team=team)
    services.check_monitor(monitor)

    moved = move(api, monitor, None).json()

    assert moved == {**api.get(f"/monitors/{monitor.pk}/").json(), "team": None}
    assert moved["latest_check"] is not None


def test_moving_keeps_every_check_hour_incident_and_alert(api, team, membership):
    monitor = create_monitor(name="erp-login")
    hour = (timezone.now() - timedelta(days=2)).replace(minute=0, second=0)
    for minute in range(3):
        Check.objects.create(
            monitor=monitor,
            checked_at=hour.replace(minute=minute),
            outcome="down",
            latency_ms=100,
            error_type="timeout",
        )
    CheckHour.objects.create(
        monitor=monitor, hour=hour, checks=60, failures=3, latency_buckets={"48": 60}
    )
    resolved = incident_rules.open_incident_for(monitor, cause="earlier")
    incident_rules.resolve_incident(resolved)
    still_open = incident_rules.open_incident_for(monitor, cause="now")
    uptime = api.get(f"/monitors/{monitor.pk}/uptime/?days=90").json()

    def counts() -> dict[str, int]:
        return {
            "checks": Check.objects.filter(monitor=monitor).count(),
            "hours": CheckHour.objects.filter(monitor=monitor).count(),
            "incidents": Incident.objects.filter(monitor=monitor).count(),
            "alerts": Alert.objects.filter(incident__monitor=monitor).count(),
        }

    before = counts()
    assert before == {"checks": 3, "hours": 1, "incidents": 2, "alerts": 3}

    for team_id in (team.pk, None):
        assert move(api, monitor, team_id).status_code == 200
        assert counts() == before
        assert Incident.objects.get(pk=still_open.pk).resolved_at is None
        assert Monitor.objects.get(pk=monitor.pk).contact == membership
        assert api.get(f"/monitors/{monitor.pk}/uptime/?days=90").json() == uptime


def test_the_same_team_again_writes_nothing(api, team):
    monitor = create_monitor(team=team)

    with CaptureQueriesContext(connection) as queries:
        response = move(api, monitor, team.pk)

    assert response.status_code == 200
    assert not [q for q in queries.captured_queries if q["sql"].startswith("UPDATE")]


@pytest.mark.parametrize("team_id", [999_999, 0, -1, 2**63, 10**30])
def test_an_id_that_is_no_team_here_is_a_400_on_team_id(api, team, team_id):
    monitor = create_monitor(team=team)

    response = move(api, monitor, team_id)

    assert (response.status_code, response.json()) == (400, UNKNOWN)
    assert Monitor.objects.get(pk=monitor.pk).team == team


def test_another_organizations_team_is_no_team_here(api, globex):
    monitor = create_monitor()
    with globex:
        theirs = Team.objects.create(name="globex-team")

    assert move(api, monitor, theirs.pk).json() == UNKNOWN


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({}, "This field is required."),
        ({"team_id": "ERP"}, "A valid integer is required."),
    ],
)
def test_team_id_must_be_sent_a_number_or_null(api, body, error):
    monitor = create_monitor()

    response = api.put(f"/monitors/{monitor.pk}/team/", body, format="json")

    assert (response.status_code, response.json()) == (400, {"team_id": [error]})


def test_a_lead_may_not_move_the_teams_monitor_anywhere(team, acme):
    erin = User.objects.create_user("erin@example.com")
    lead = membership_of(erin, role=Membership.Role.MEMBER)
    team.members.create(membership=lead, role=TeamRole.LEAD)
    payroll = create_team("Payroll")
    monitor = create_monitor(team=team)

    for team_id in (payroll.pk, None):
        response = move(client_for(erin), monitor, team_id)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert Monitor.objects.get(pk=monitor.pk).team == team


def test_what_is_not_there_and_an_invalid_body_come_before_the_role(team, acme):
    reader = client_of("reader@example.com")
    monitor = create_monitor()

    missing = reader.put("/monitors/999999/team/", {"team_id": None}, format="json")
    invalid = reader.put(f"/monitors/{monitor.pk}/team/", {}, format="json")
    unknown = move(reader, monitor, 999_999)
    refused = move(reader, monitor, team.pk)

    assert (missing.status_code, missing.json()) == (
        404,
        {"detail": "Monitor 999999 not found."},
    )
    assert (invalid.status_code, unknown.status_code) == (400, 400)
    assert (refused.status_code, refused.json()) == (403, REFUSED)


def test_a_monitor_deleted_after_it_was_read_is_a_404(api, team, monkeypatch):
    monitor = create_monitor()
    read = services.get_monitor

    def deleted_after_reading(pk, caller):
        found = read(pk, caller)
        Monitor.objects.filter(pk=pk).delete()
        return found

    monkeypatch.setattr(services, "get_monitor", deleted_after_reading)

    response = move(api, monitor, team.pk)

    assert (response.status_code, response.json()) == (
        404,
        {"detail": f"Monitor {monitor.pk} not found."},
    )


def test_a_team_deleted_after_it_was_read_fails_the_update_not_the_commit(
    api, monkeypatch
):
    """The team foreign key is checked at the UPDATE, inside the test's transaction
    that never commits: deferred to the commit, the monitor would be moved."""
    monitor = create_monitor()
    gone = Team(pk=999_999, name="gone")
    monkeypatch.setattr(services, "given_team", lambda pk, field: gone)

    response = move(api, monitor, gone.pk)

    assert (response.status_code, response.json()) == (400, UNKNOWN)
    assert Monitor.objects.get(pk=monitor.pk).team is None


@pytest.mark.parametrize("count", [1, 20])
def test_moving_takes_the_same_queries_however_long_its_history(
    admin, team, django_assert_num_queries, count
):
    """SET search_path, the token's user with their membership, the monitor as a
    read loads it, a savepoint, SET CONSTRAINTS, the monitor's row locked, the
    team, the UPDATE in a savepoint of its own, the two releases, the audit entry
    (the mover's account, the INSERT), and for the answer the monitor read again, its
    tags and the alert routes: nothing else about its checks or incidents is read or
    written."""
    monitor = create_monitor()
    Check.objects.bulk_create(
        Check(monitor=monitor, outcome="up", latency_ms=10) for _ in range(count)
    )
    for _ in range(count):
        incident_rules.resolve_incident(incident_rules.open_incident_for(monitor))

    with django_assert_num_queries(16):
        assert move(admin, monitor, team.pk).status_code == 200
