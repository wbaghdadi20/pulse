"""Every change to a team and its people writes one entry, through the API; a refused
one none."""

from decimal import Decimal

import pytest

from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import client_with_key, create_api_key, create_monitor, create_team

from .conftest import REQUEST_ID, actor_of, as_, entries, only_entry, person

pytestmark = pytest.mark.django_db


def test_creating_a_team(api, user):
    response = api.post(
        "/teams/", {"name": "Billing"}, format="json", HTTP_X_REQUEST_ID=REQUEST_ID
    )

    assert response.status_code == 201
    entry = only_entry()
    assert entry["action"] == "team.created"
    assert (entry["target_type"], entry["target_id"]) == ("team", response.json()["id"])
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["changes"] == {
        "name": {"after": "Billing"},
        "degraded_latency_ms": {"after": None},
        "availability_target": {"after": None},
    }
    assert entry["request_id"] == REQUEST_ID


def test_a_lead_renaming_their_team(db):
    lead = person("lead@example.com")
    team = create_team("ERP", people={lead: TeamRole.LEAD})

    response = as_(lead).patch(
        f"/teams/{team.pk}/", {"name": "Billing", "degraded_latency_ms": 800}
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "team.updated"
    assert actor_of(entry) == (lead.user_id, "lead@example.com", "member", "lead")
    assert entry["changes"] == {
        "name": {"before": "ERP", "after": "Billing"},
        "degraded_latency_ms": {"before": None, "after": 800},
    }


def test_a_lead_setting_their_teams_availability_target(db):
    lead = person("lead@example.com")
    team = create_team("ERP", people={lead: TeamRole.LEAD})

    response = as_(lead).patch(
        f"/teams/{team.pk}/", {"availability_target": "99.9"}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "team.updated"
    assert actor_of(entry) == (lead.user_id, "lead@example.com", "member", "lead")
    assert entry["changes"] == {
        "availability_target": {"before": None, "after": "99.900"}
    }


def test_sending_the_teams_stored_target_again_writes_nothing(api):
    team = create_team(availability_target=Decimal("99.9"))

    response = api.patch(
        f"/teams/{team.pk}/", {"availability_target": 99.9}, format="json"
    )

    assert response.status_code == 200
    assert entries() == []


@pytest.mark.parametrize(("target", "status"), [(100, 400), ("99.9", 403)])
def test_a_team_member_refused_a_target_writes_nothing(db, target, status):
    carol = person("carol@example.com")
    team = create_team("ERP", people={carol: TeamRole.MEMBER})

    response = as_(carol).patch(
        f"/teams/{team.pk}/", {"availability_target": target}, format="json"
    )

    assert response.status_code == status
    assert entries() == []


def test_a_rename_that_changes_nothing_writes_nothing(api, team):
    response = api.patch(f"/teams/{team.pk}/", {"name": team.name})

    assert response.status_code == 200
    assert entries() == []


def test_deleting_a_team(api, user):
    team = create_team(
        "ERP", degraded_latency_ms=500, availability_target=Decimal("99.9")
    )

    response = api.delete(f"/teams/{team.pk}/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "team.deleted"
    assert (entry["target_type"], entry["target_id"]) == ("team", team.pk)
    assert entry["changes"] == {
        "name": {"before": "ERP"},
        "degraded_latency_ms": {"before": 500},
        "availability_target": {"before": "99.900"},
    }


def test_a_team_deleted_with_ended_keys_records_the_team_only(api):
    from django.utils import timezone

    team = create_team()
    create_api_key("member", team=team, revoked_at=timezone.now())

    assert api.delete(f"/teams/{team.pk}/").status_code == 204
    assert [e["action"] for e in entries()] == ["team.deleted"]


def test_a_team_refused_for_its_monitors_writes_nothing(api, team):
    create_monitor(team=team)

    assert api.delete(f"/teams/{team.pk}/").status_code == 409
    assert entries() == []


def test_a_lead_adding_a_member(db):
    lead = person("lead@example.com")
    carol = person("carol@example.com")
    team = create_team(people={lead: TeamRole.LEAD})

    response = as_(lead).post(
        f"/teams/{team.pk}/members/",
        {"email": "carol@example.com", "role": "member"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 201
    entry = only_entry()
    assert entry["action"] == "team.member_added"
    assert (entry["target_type"], entry["target_id"]) == ("team", team.pk)
    assert actor_of(entry) == (lead.user_id, "lead@example.com", "member", "lead")
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {"role": {"after": "member"}}
    assert entry["request_id"] == REQUEST_ID
    assert carol.pk


def test_an_owner_acting_on_a_team_they_are_not_in(api, user):
    person("carol@example.com")
    team = create_team()

    api.post(
        f"/teams/{team.pk}/members/",
        {"email": "carol@example.com", "role": "lead"},
        format="json",
    )

    entry = only_entry()
    assert actor_of(entry) == (user.pk, user.email, "owner", "")


def test_changing_someones_team_role(api, user):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})

    response = api.patch(
        f"/teams/{team.pk}/members/{carol.pk}/",
        {"role": "lead"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "team.member_role_changed"
    assert (entry["target_type"], entry["target_id"]) == ("team", team.pk)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {"role": {"before": "member", "after": "lead"}}
    assert entry["request_id"] == REQUEST_ID


def test_the_same_team_role_again_writes_nothing(api):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})

    api.patch(
        f"/teams/{team.pk}/members/{carol.pk}/", {"role": "member"}, format="json"
    )

    assert entries() == []


def test_removing_someone_from_a_team(api, user):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})

    response = api.delete(
        f"/teams/{team.pk}/members/{carol.pk}/", HTTP_X_REQUEST_ID=REQUEST_ID
    )

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "team.member_removed"
    assert (entry["target_type"], entry["target_id"]) == ("team", team.pk)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["request_id"] == REQUEST_ID
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {"role": {"before": "member"}}


def test_leaving_a_team(db):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.LEAD})

    response = as_(carol).delete(f"/teams/{team.pk}/members/{carol.pk}/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "team.member_left"
    assert actor_of(entry) == (carol.user_id, "carol@example.com", "member", "lead")
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {"role": {"before": "lead"}}


def test_a_team_key_renaming_its_team(db):
    team = create_team("ERP")
    key, _ = create_api_key("lead", team=team)

    response = client_with_key(_).patch(f"/teams/{team.pk}/", {"name": "Billing"})

    assert response.status_code == 200
    assert actor_of(only_entry()) == (None, f"key:{key.prefix}", "member", "lead")


def test_refused_team_changes_write_nothing(db):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})
    other = person("dave@example.com", Membership.Role.MEMBER)
    client = as_(carol)

    assert client.post("/teams/", {"name": "x"}).status_code == 403
    assert client.patch(f"/teams/{team.pk}/", {"name": "x"}).status_code == 403
    assert client.delete(f"/teams/{team.pk}/").status_code == 403
    added = client.post(
        f"/teams/{team.pk}/members/",
        {"email": "dave@example.com", "role": "member"},
        format="json",
    )
    assert added.status_code == 403
    assert client.patch(f"/teams/{team.pk + 99}/", {"name": "x"}).status_code == 404
    assert entries() == []
    assert Team.objects.get(pk=team.pk).name == "ERP"
    assert other.pk
