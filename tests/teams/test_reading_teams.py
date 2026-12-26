"""GET /teams/ and /teams/<id>/: every member reads every team of the organization
and who is in it, in a fixed number of queries. Other organizations' teams: the
tenancy test, tests/orgs/test_every_route.py."""

from decimal import Decimal

import pytest

from accounts.models import User
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import client_for, create_team, membership_of

pytestmark = pytest.mark.django_db

LEAD = TeamRole.LEAD
MEMBER = TeamRole.MEMBER


def member(email: str) -> Membership:
    return membership_of(User.objects.create_user(email))


def test_the_list_is_every_team_by_name_with_its_size_and_leads(api):
    carol, alice, bob = (member(f"{n}@example.com") for n in ("carol", "alice", "bob"))
    create_team("payroll", {bob: MEMBER})
    erp = create_team(
        "ERP",
        {carol: LEAD, alice: LEAD, bob: MEMBER},
        availability_target=Decimal("99.9"),
    )
    create_team("Apps")

    page = api.get("/teams/").json()

    assert page["count"] == 3
    assert [team["name"] for team in page["results"]] == ["Apps", "ERP", "payroll"]
    (shown,) = [team for team in page["results"] if team["name"] == "ERP"]
    assert shown == {
        "id": erp.pk,
        "name": "ERP",
        "degraded_latency_ms": None,
        "availability_target": "99.900",
        "availability_target_from": None,
        "availability_target_in_force": None,
        "members": 3,
        "leads": [
            {"id": alice.pk, "email": "alice@example.com"},
            {"id": carol.pk, "email": "carol@example.com"},
        ],
        "created_at": erp.created_at.isoformat().replace("+00:00", "Z"),
    }
    assert [team["leads"] for team in page["results"] if team["name"] != "ERP"] == [
        [],
        [],
    ]


def test_an_organization_without_teams_has_an_empty_list(api):
    assert api.get("/teams/").json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }


def test_the_list_is_paginated_by_name(api):
    for name in ("c", "a", "b"):
        create_team(name)

    page = api.get("/teams/?limit=2&offset=1").json()

    assert page["count"] == 3
    assert [team["name"] for team in page["results"]] == ["b", "c"]
    assert page["previous"] is not None and page["next"] is None


@pytest.mark.parametrize("count", [1, 20])
def test_the_list_takes_five_queries_however_many_teams_and_people(
    api, membership, django_assert_num_queries, count
):
    """SET search_path into the organization, the token's user with their
    membership, COUNT, the page with each team's size, then every lead of the page."""
    people = [member(f"p{n}@example.com") for n in range(3)]
    for n in range(count):
        create_team(f"t{n}", {people[0]: LEAD, people[1]: LEAD, people[2]: MEMBER})

    with django_assert_num_queries(5):
        results = api.get("/teams/?limit=100").json()["results"]

    assert [len(team["leads"]) for team in results] == [2] * count


def test_a_team_shows_its_roster_by_email(api):
    carol, alice = member("carol@example.com"), member("alice@example.com")
    erp = create_team("ERP", {carol: LEAD, alice: MEMBER})
    added = {
        row.membership_id: row.created_at.isoformat().replace("+00:00", "Z")
        for row in erp.members.all()
    }

    shown = api.get(f"/teams/{erp.pk}/").json()

    assert shown["members"] == 2
    assert shown["leads"] == [{"id": carol.pk, "email": "carol@example.com"}]
    assert shown["roster"] == [
        {
            "id": alice.pk,
            "email": "alice@example.com",
            "role": "member",
            "added_at": added[alice.pk],
        },
        {
            "id": carol.pk,
            "email": "carol@example.com",
            "role": "lead",
            "added_at": added[carol.pk],
        },
    ]


@pytest.mark.parametrize("people", [1, 20])
def test_a_team_takes_five_queries_however_many_people(
    api, membership, django_assert_num_queries, people
):
    """As the list, but the team itself, then its leads, then its roster."""
    erp = create_team(
        "ERP", {member(f"p{n}@example.com"): MEMBER for n in range(people)}
    )

    with django_assert_num_queries(5):
        roster = api.get(f"/teams/{erp.pk}/").json()["roster"]

    assert len(roster) == people


def test_an_unknown_team_is_a_404_naming_it(api):
    response = api.get("/teams/999999/")

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Team 999999 not found."},
    )


def test_a_member_in_no_team_reads_every_team(acme):
    reader = User.objects.create_user("reader@example.com")
    membership_of(reader, acme)
    erp = create_team("ERP", {member("alice@example.com"): LEAD})

    assert client_for(reader).get("/teams/").json()["count"] == 1
    assert client_for(reader).get(f"/teams/{erp.pk}/").status_code == 200


def test_each_organization_answers_its_own_team_for_the_same_id(api, globex):
    """Each schema has its own sequence: ids repeat across organizations."""
    ours = create_team("acme-team")
    with globex:
        theirs = Team.objects.create(id=ours.pk, name="globex-team")

    assert api.get(f"/teams/{ours.pk}/").json()["name"] == "acme-team"
    assert theirs.pk == ours.pk


def test_someone_whose_account_is_gone_shows_without_an_email(api):
    gone = member("gone@example.com")
    erp = create_team("ERP", {gone: LEAD})
    assert gone.user
    gone.user.delete()

    shown = api.get(f"/teams/{erp.pk}/").json()

    assert shown["leads"] == [{"id": gone.pk, "email": None}]
    assert [entry["email"] for entry in shown["roster"]] == [None]


def test_a_membership_of_another_organization_never_shows_its_email(api, globex):
    """Only a write that skips the services can store one (team_member_problems)."""
    outsider = membership_of(User.objects.create_user("gina@example.com"), globex)
    erp = create_team("ERP", {outsider: LEAD})

    shown = api.get(f"/teams/{erp.pk}/").json()

    assert shown["leads"] == [{"id": outsider.pk, "email": None}]
    assert "gina@example.com" not in str(shown)
