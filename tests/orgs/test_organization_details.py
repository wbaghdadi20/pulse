"""GET and PATCH /t/<slug>/: the organization as its members see it, and the list of
websites that may read its status API from a browser. Non-members and callers
without a token: the tenancy test (tests/orgs/test_every_route.py)."""

import logging

import pytest

from accounts.models import User
from orgs.models import Membership, Organization
from tests.conftest import client_for, membership_of

pytestmark = pytest.mark.django_db

LISTED = ["https://acme.com", "http://localhost:3000"]


def origins_of(slug: str) -> list[str]:
    return list(Organization.objects.get(slug=slug).status_origins)


def test_a_member_gets_the_organization_and_their_role(api, acme):
    response = api.get("/t/acme/")

    assert response.status_code == 200
    assert response.json() == {
        "slug": "acme",
        "name": "Acme",
        "role": "owner",
        "created_at": acme.created_at.isoformat().replace("+00:00", "Z"),
        "status_origins": [],
    }


def test_each_organization_answers_with_its_own_details(globex):
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)
    Organization.objects.filter(pk=globex.pk).update(status_origins=LISTED)

    body = client_for(gina, "globex").get("/t/globex/").json()

    assert (body["slug"], body["name"], body["status_origins"]) == (
        "globex",
        "Globex",
        LISTED,
    )
    assert origins_of("acme") == []


def test_reading_it_takes_no_query_beyond_the_callers_membership(
    api, django_assert_num_queries
):
    api.get("/t/acme/")  # the default owner's membership now exists

    # SET search_path, then the token's user with their membership and organization.
    with django_assert_num_queries(2):
        assert api.get("/t/acme/").status_code == 200


def test_the_owner_replaces_the_list(api):
    response = api.patch("/t/acme/", {"status_origins": LISTED}, format="json")

    assert response.status_code == 200
    assert response.json()["status_origins"] == LISTED
    assert origins_of("acme") == LISTED
    assert api.get("/t/acme/").json()["status_origins"] == LISTED


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_the_owner_and_an_admin_may_change_the_list(acme, role):
    person = User.objects.create_user(f"{role}@example.com")
    membership_of(person, role=Membership.Role(role))

    response = client_for(person).patch(
        "/t/acme/", {"status_origins": LISTED}, format="json"
    )

    assert response.status_code == 200
    assert (response.json()["role"], origins_of("acme")) == (role, LISTED)


@pytest.mark.parametrize(
    "body", [{"status_origins": LISTED}, {"status_origins": "not a list"}, {}]
)
def test_a_member_may_not_and_is_refused_before_the_body_is_read(api, acme, body):
    Organization.objects.filter(pk=acme.pk).update(status_origins=["https::/a.com"])
    carol = User.objects.create_user("carol@example.com")
    membership_of(carol, role=Membership.Role.MEMBER)

    response = client_for(carol).patch("/t/acme/", body, format="json")

    assert response.status_code == 403
    assert response.json() == {
        "detail": "Your role in this organization does not allow this.",
        "code": "role_not_allowed",
    }
    assert origins_of("acme") == ["https::/a.com"]
    assert client_for(carol).get("/t/acme/").json()["role"] == "member"


def test_an_empty_list_removes_every_origin(api, acme):
    Organization.objects.filter(pk=acme.pk).update(status_origins=LISTED)

    response = api.patch("/t/acme/", {"status_origins": []}, format="json")

    assert response.status_code == 200
    assert response.json()["status_origins"] == []
    assert origins_of("acme") == []


def test_slug_and_name_are_read_only_and_ignored(api):
    response = api.patch(
        "/t/acme/",
        {"slug": "other", "name": "Other", "status_origins": LISTED},
        format="json",
    )

    assert response.status_code == 200
    assert (response.json()["slug"], response.json()["name"]) == ("acme", "Acme")
    assert Organization.objects.filter(slug="acme", name="Acme").exists()
    assert origins_of("acme") == LISTED


def test_a_patch_without_the_list_changes_nothing(api, acme):
    Organization.objects.filter(pk=acme.pk).update(status_origins=LISTED)

    response = api.patch("/t/acme/", {"name": "Other"}, format="json")

    assert response.status_code == 200
    assert response.json()["status_origins"] == LISTED


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("https://acme.com/", "https://acme.com/: a path is not allowed, not even /"),
        ("https://acme.com?a=1", "https://acme.com?a=1: a query is not allowed"),
        ("https://acme.com#x", "https://acme.com#x: a fragment is not allowed"),
        ("https://me@acme.com", "https://me@acme.com: user info is not allowed"),
        ("https://*.acme.com", "https://*.acme.com: a wildcard is not allowed"),
        (
            "https://acme.com:443",
            "https://acme.com:443: leave out 443, the default port: browsers never send it",
        ),
        ("null", "null: must start with http:// or https://"),
        (7, "7: not a string"),
        ("https://Acme.com", "https://Acme.com: must be lowercase"),
        ("https://acme..com", "https://acme..com: not a valid host"),
        ("https://acme.com:0", "https://acme.com:0: not a valid port"),
    ],
)
def test_a_refused_entry_is_a_400_naming_it_and_nothing_is_saved(
    api, acme, entry, message
):
    Organization.objects.filter(pk=acme.pk).update(status_origins=LISTED)

    response = api.patch(
        "/t/acme/", {"status_origins": ["https://new.example", entry]}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {"status_origins": [message]}
    assert origins_of("acme") == LISTED


def test_of_two_bad_entries_the_first_is_named(api):
    sent = ["https://ok.example", "ftp://acme.com", "https://acme.com/"]

    response = api.patch("/t/acme/", {"status_origins": sent}, format="json")

    assert response.json() == {
        "status_origins": ["ftp://acme.com: must start with http:// or https://"]
    }


def test_a_duplicate_is_refused_and_nothing_is_saved(api):
    sent = ["https://acme.com", "http://localhost:3000", "https://acme.com"]

    response = api.patch("/t/acme/", {"status_origins": sent}, format="json")

    assert response.status_code == 400
    assert response.json() == {"status_origins": ["https://acme.com: listed twice"]}
    assert origins_of("acme") == []


@pytest.mark.parametrize("sent", ["https://acme.com", None, {"a": "b"}])
def test_anything_but_a_list_is_refused(api, sent):
    response = api.patch("/t/acme/", {"status_origins": sent}, format="json")

    assert response.status_code == 400
    assert origins_of("acme") == []


def test_a_change_is_logged_with_the_organization_and_how_many_not_which(api, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.services"):
        api.patch("/t/acme/", {"status_origins": LISTED}, format="json")

    (record,) = [r for r in caplog.records if r.name == "orgs.services"]
    assert record.getMessage() == "status origins of acme changed: 2 listed"
    assert not any(origin in caplog.text for origin in LISTED)


def test_a_refused_change_is_not_logged(api, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.services"):
        api.patch("/t/acme/", {"status_origins": ["*"]}, format="json")

    assert [r for r in caplog.records if r.name == "orgs.services"] == []
