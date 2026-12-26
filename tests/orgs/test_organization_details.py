"""GET /t/<slug>/: the organization as its members see it. Non-members and callers
without a token: the tenancy test (tests/orgs/test_every_route.py)."""

from unittest.mock import ANY

import pytest

from accounts.models import User
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import client_for, create_team, membership_of

pytestmark = pytest.mark.django_db


def test_a_member_gets_the_organization_and_their_role(api, acme):
    response = api.get("/t/acme/")

    assert response.status_code == 200
    assert response.json() == {
        "organization_id": str(acme.public_id),
        "slug": "acme",
        "name": "Acme",
        "role": "owner",
        "created_at": acme.created_at.isoformat().replace("+00:00", "Z"),
        "teams": [],
        "warnings": [
            {
                "code": "no_default_destination",
                "detail": "Alerts that match no route are not delivered.",
            }
        ],
    }


def test_each_organization_answers_with_its_own_details(globex):
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)

    body = client_for(gina, "globex").get("/t/globex/").json()

    assert (body["organization_id"], body["slug"], body["name"], body["role"]) == (
        str(globex.public_id),
        "globex",
        "Globex",
        "owner",
    )


def test_a_member_gets_their_teams_by_name_with_their_role_in_each(api, membership):
    for name, role in (("payroll", TeamRole.MEMBER), ("ERP", TeamRole.LEAD)):
        create_team(name, {membership: role})
    create_team("Billing")

    assert api.get("/t/acme/").json()["teams"] == [
        {"id": Team.objects.get(name="ERP").pk, "name": "ERP", "role": "lead"},
        {
            "id": Team.objects.get(name="payroll").pk,
            "name": "payroll",
            "role": "member",
        },
    ]


def test_their_teams_in_another_organization_are_not_listed(api, membership, globex):
    with globex:
        theirs = membership_of(membership.user, globex)
        create_team("Globex team", {theirs: TeamRole.LEAD})

    assert api.get("/t/acme/").json()["teams"] == []
    assert client_for(membership.user, "globex").get("/t/globex/").json()["teams"] == [
        {"id": ANY, "name": "Globex team", "role": "lead"}
    ]


@pytest.mark.parametrize("teams", [0, 1, 20])
def test_reading_it_takes_two_queries_beyond_the_callers_membership(
    api, membership, django_assert_num_queries, teams
):
    for n in range(teams):
        create_team(f"team-{n}", {membership: TeamRole.MEMBER})

    # SET search_path, the token's user with their membership and organization, then
    # their places in teams with the teams, then whether a default route exists.
    with django_assert_num_queries(4):
        assert len(api.get("/t/acme/").json()["teams"]) == teams


@pytest.mark.parametrize("method", ["post", "put", "patch"])
def test_nothing_about_it_can_be_changed_here(api, method):
    """Only deleted (tests/orgs/test_organization_deletion.py)."""
    response = getattr(api, method)("/t/acme/", {"name": "Other"}, format="json")

    assert response.status_code == 405
    assert api.get("/t/acme/").json()["name"] == "Acme"


@pytest.mark.parametrize("role", ["admin", "member"])
def test_an_admin_or_a_member_gets_their_role(api, role):
    """The default account is acme's owner; one owner each."""
    them = User.objects.create_user(f"{role}@example.com")
    membership_of(them, role=Membership.Role(role))

    assert client_for(them).get("/t/acme/").json()["role"] == role
