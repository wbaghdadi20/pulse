"""GET /me/organizations: the organizations the caller is an active member of. About
the person, so outside /t/<slug>/."""

import pytest
from rest_framework.test import APIClient

from accounts.models import User
from orgs.models import Membership, Organization
from orgs.tenancy import in_public
from tests.conftest import mark_deleted, membership_of, organization_row, token_for

pytestmark = pytest.mark.django_db


def as_user(user: User) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(user)}")
    return client


def answer(org: Organization) -> dict[str, str | None]:
    return {
        "organization_id": str(org.public_id),
        "slug": org.slug,
        "name": org.name,
        "role": "owner",
    }


def test_a_member_of_several_organizations_gets_them_all_by_name(acme, globex):
    # The newest first by name: neither id nor creation order gives this order.
    with in_public():  # a row only: no schema is needed to be a member
        newest = organization_row("Aardvark", "aardvark")
    alice = User.objects.create_user("alice@example.com")
    for org in (globex, newest, acme):
        membership_of(alice, org)

    response = as_user(alice).get("/me/organizations")

    assert response.status_code == 200
    assert response.json() == [
        answer(newest),
        answer(acme),
        answer(globex),
    ]


def test_only_the_callers_own_organizations(acme, globex):
    membership_of(User.objects.create_user("alice@example.com"), acme)
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)

    assert as_user(gina).get("/me/organizations").json() == [answer(globex)]


def test_a_deleted_organization_is_left_out(acme, globex):
    alice = User.objects.create_user("alice@example.com")
    for org in (acme, globex):
        membership_of(alice, org)
    mark_deleted(acme)

    assert as_user(alice).get("/me/organizations").json() == [answer(globex)]


def test_each_organization_shows_the_callers_role_there(acme, globex):
    alice = User.objects.create_user("alice@example.com")
    membership_of(alice, acme)  # acme's first member: its owner
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)
    membership_of(gina, acme, role=Membership.Role.ADMIN)

    roles = {
        o["slug"]: o["role"] for o in as_user(gina).get("/me/organizations").json()
    }

    assert roles == {"acme": "admin", "globex": "owner"}


def test_a_person_in_no_organization_gets_an_empty_list(acme):
    membership_of(User.objects.create_user("alice@example.com"), acme)
    nobody = User.objects.create_user("nobody@example.com")

    response = as_user(nobody).get("/me/organizations")

    assert (response.status_code, response.json()) == (200, [])


def test_without_a_token_it_is_a_401(db):
    assert APIClient().get("/me/organizations").status_code == 401


def test_the_list_is_one_query_however_many_organizations(
    acme, globex, django_assert_num_queries
):
    alice = User.objects.create_user("alice@example.com")
    membership_of(alice, acme)
    membership_of(alice, globex)
    client = as_user(alice)

    # SET public (the tests start in acme), the token's user as on every route, then
    # the memberships with their organizations: one query for the list.
    with django_assert_num_queries(3):
        assert len(client.get("/me/organizations").json()) == 2
