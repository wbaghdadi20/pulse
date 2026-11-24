"""GET /me/organizations: the organizations the caller is an active member of. About
the person, so outside /t/<slug>/."""

import pytest
from rest_framework.test import APIClient

from accounts import tokens
from accounts.models import User
from orgs.models import Organization
from orgs.tenancy import in_public
from tests.conftest import membership_of

pytestmark = pytest.mark.django_db


def as_user(user: User) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens.issue(user.pk)}")
    return client


def test_a_member_of_several_organizations_gets_them_all_by_name(acme, globex):
    # The newest first by name: neither id nor creation order gives this order.
    with in_public():  # a row only: no schema is needed to be a member
        newest = Organization.objects.create(
            name="Aardvark", slug="aardvark", schema_name="org_aardvark"
        )
    walid = User.objects.create_user("walid@example.com")
    for org in (globex, newest, acme):
        membership_of(walid, org)

    response = as_user(walid).get("/me/organizations")

    assert response.status_code == 200
    assert response.json() == [
        {"slug": "aardvark", "name": "Aardvark", "role": "owner"},
        {"slug": "acme", "name": "Acme", "role": "owner"},
        {"slug": "globex", "name": "Globex", "role": "owner"},
    ]


def test_only_the_callers_own_organizations(acme, globex):
    membership_of(User.objects.create_user("alice@example.com"), acme)
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)

    assert as_user(gina).get("/me/organizations").json() == [
        {"slug": "globex", "name": "Globex", "role": "owner"}
    ]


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
    walid = User.objects.create_user("walid@example.com")
    membership_of(walid, acme)
    membership_of(walid, globex)
    client = as_user(walid)

    # SET public (the tests start in acme), the token's user as on every route, then
    # the memberships with their organizations: one query for the list.
    with django_assert_num_queries(3):
        assert len(client.get("/me/organizations").json()) == 2
