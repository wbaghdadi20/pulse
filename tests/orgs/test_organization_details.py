"""GET /t/<slug>/: the organization as its members see it. Non-members and callers
without a token: the tenancy test (tests/orgs/test_every_route.py)."""

import pytest

from accounts.models import User
from orgs.models import Membership
from tests.conftest import client_for, membership_of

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


def test_reading_it_takes_no_query_beyond_the_callers_membership(
    api, django_assert_num_queries
):
    api.get("/t/acme/")  # the default owner's membership now exists

    # SET search_path, then the token's user with their membership and organization.
    with django_assert_num_queries(2):
        assert api.get("/t/acme/").status_code == 200


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_nothing_about_it_can_be_changed_here(api, method):
    response = getattr(api, method)("/t/acme/", {"name": "Other"}, format="json")

    assert response.status_code == 405
    assert api.get("/t/acme/").json()["name"] == "Acme"


@pytest.mark.parametrize("role", ["admin", "member"])
def test_an_admin_or_a_member_gets_their_role(api, role):
    """The default account is acme's owner; one owner each."""
    them = User.objects.create_user(f"{role}@example.com")
    membership_of(them, role=Membership.Role(role))

    assert client_for(them).get("/t/acme/").json()["role"] == role
