"""Making, listing and revoking API keys: POST, GET /t/<slug>/api-keys/ and DELETE
/t/<slug>/api-keys/<id>/."""

import hashlib
import logging
from datetime import timedelta

import pytest
from django.db.models.functions import Now

from apikeys import keys
from apikeys.models import ApiKey
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import (
    api_key_creator_problems,
    client_for,
    client_with_key,
    create_api_key,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db
ORGANIZATION_KEY = {
    "name": "deploy",
    "team_id": None,
    "role": "admin",
    "expires_in_days": None,
}
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}


def person(email: str, role: Membership.Role) -> Membership:
    from accounts.models import User

    return membership_of(User.objects.create_user(email), role=role)


@pytest.fixture
def admin(acme) -> Membership:
    return person("admin@example.com", Membership.Role.ADMIN)


@pytest.fixture
def erp(acme):
    return create_team("ERP")


def make(client, **fields):
    return client.post("/api-keys/", {**ORGANIZATION_KEY, **fields})


@pytest.mark.parametrize(
    ("caller", "team", "role"),
    [
        ("owner", False, "admin"),
        ("owner", True, "lead"),
        ("admin", False, "member"),
        ("admin", True, "member"),
    ],
)
def test_the_owner_and_admins_make_keys_shown_once_and_stored_as_a_hash(
    api, admin, erp, caplog, caller, team, role
):
    client = api if caller == "owner" else client_for(admin.user)
    caplog.set_level(logging.INFO)

    response = make(
        client,
        name="ERP deploy",
        team_id=erp.pk if team else None,
        role=role,
        expires_in_days=90,
    )

    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    secret = body.pop("key")
    assert keys.is_well_formed(secret)
    stored = ApiKey.objects.get()
    assert body == {
        "id": stored.pk,
        "name": "ERP deploy",
        "prefix": secret[10:18],
        "team": {"id": erp.pk, "name": "ERP"} if team else None,
        "role": role,
        "created_at": body["created_at"],
        "expires_at": body["expires_at"],
    }
    assert stored.expires_at is not None
    assert stored.expires_at - stored.created_at == timedelta(days=90)
    assert stored.key_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert stored.prefix == secret[10:18]
    (line,) = [
        r for r in caplog.records if r.getMessage().startswith("api_key_created")
    ]
    assert line.api_key_id == stored.pk
    assert stored.prefix in line.getMessage() and role in line.getMessage()
    assert (getattr(line, "team_id", None)) == (erp.pk if team else None)
    assert api_key_creator_problems() == []


def test_a_key_that_never_expires(api):
    response = make(api)

    assert response.json()["expires_at"] is None


def test_the_list_never_shows_a_key_or_its_hash(api):
    secret = make(api).json()["key"]
    stored = ApiKey.objects.get()

    listed = api.get("/api-keys/")

    assert listed.headers["Cache-Control"] == "no-store"
    assert secret not in listed.content.decode()
    assert stored.key_hash not in listed.content.decode()
    assert set(listed.json()["results"][0]) == {
        "id",
        "name",
        "prefix",
        "team",
        "role",
        "created_by",
        "created_at",
        "expires_at",
        "last_used_at",
        "revoked_at",
    }


@pytest.mark.parametrize(
    ("fields", "errors"),
    [
        ({"name": ""}, {"name": ["This field may not be blank."]}),
        ({"name": "   "}, {"name": ["This field may not be blank."]}),
        (
            {"name": "x" * 101},
            {"name": ["Ensure this field has no more than 100 characters."]},
        ),
        ({"role": "owner"}, {"role": ['"owner" is not a valid choice.']}),
        ({"team_id": "ERP"}, {"team_id": ["A valid integer is required."]}),
        (
            {"expires_in_days": 0},
            {"expires_in_days": ["Ensure this value is greater than or equal to 1."]},
        ),
        (
            {"expires_in_days": 366},
            {"expires_in_days": ["Ensure this value is less than or equal to 365."]},
        ),
        (
            {"expires_in_days": "soon"},
            {"expires_in_days": ["A valid integer is required."]},
        ),
        (
            {"role": "lead"},
            {"role": ["An organization key's role is admin or member."]},
        ),
    ],
)
def test_a_body_that_is_refused_answers_400_by_field(api, fields, errors):
    response = make(api, **fields)

    assert (response.status_code, response.json()) == (400, errors)
    assert not ApiKey.objects.exists()


@pytest.mark.parametrize("missing", ["name", "team_id", "role", "expires_in_days"])
def test_every_field_is_required(api, missing):
    body = {k: v for k, v in ORGANIZATION_KEY.items() if k != missing}

    response = api.post("/api-keys/", body)

    assert response.status_code == 400
    assert response.json() == {missing: ["This field is required."]}


def test_a_team_keys_role_is_lead_or_member(api, erp):
    response = make(api, team_id=erp.pk, role="admin")

    assert response.json() == {"role": ["A team key's role is lead or member."]}


def test_a_team_of_another_organization_is_unknown(api, erp, globex):
    with globex:
        other = Team.objects.create(pk=erp.pk + 1000, name="Globex team")
    assert not Team.objects.filter(pk=other.pk).exists()

    response = make(api, team_id=other.pk, role="member")

    assert (response.status_code, response.json()) == (
        400,
        {"team_id": ["No team of this organization has this id."]},
    )


def test_the_boundaries_of_the_name_and_the_expiry_pass(api):
    assert make(api, name="x" * 100, expires_in_days=365).status_code == 201
    assert ApiKey.objects.get().name == "x" * 100


def test_the_name_is_stored_trimmed(api):
    make(api, name="  deploy  ")

    assert ApiKey.objects.get().name == "deploy"


@pytest.mark.parametrize("place", ["lead", "team member", "in no team"])
def test_members_cannot_make_list_or_revoke_keys(acme, erp, place):
    member = person("member@example.com", Membership.Role.MEMBER)
    if place != "in no team":
        create_team(
            "Payroll", {member: TeamRole.LEAD if place == "lead" else TeamRole.MEMBER}
        )
    stored, _ = create_api_key("member")
    assert member.user is not None
    client = client_for(member.user)

    for response in (
        make(client),
        make(client, name=""),
        client.get("/api-keys/"),
        client.delete(f"/api-keys/{stored.pk}/"),
        client.delete("/api-keys/999999/"),
    ):
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_no_key_makes_lists_or_revokes_keys(acme):
    stored, secret = create_api_key("admin")
    client = client_with_key(secret)

    for response in (
        make(client),
        client.get("/api-keys/"),
        client.delete(f"/api-keys/{stored.pk}/"),
    ):
        assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)


def test_the_51st_key_not_revoked_answers_409_until_one_is_revoked(api):
    for _ in range(50):
        create_api_key("member")
    ApiKey.objects.filter(pk=ApiKey.objects.earliest("id").pk).update(
        created_at=Now() - timedelta(days=2), expires_at=Now() - timedelta(days=1)
    )

    refused = make(api)

    assert (refused.status_code, refused.json()) == (
        409,
        {
            "detail": "This organization has reached its limit of 50 for max_api_keys.",
            "code": "limit_reached",
            "limit": "max_api_keys",
            "value": 50,
        },
    )
    assert ApiKey.objects.count() == 50
    api.delete(f"/api-keys/{ApiKey.objects.latest('id').pk}/")
    assert make(api).status_code == 201


def test_a_demoted_admin_is_refused_under_the_lock(admin, monkeypatch):
    """The role is read again after the organization's lock: changed between the
    request's own check and the service, it is the new one that holds."""
    from orgs import members

    lock = members.lock_organization

    def demoted_meanwhile(org_id):
        Membership.objects.filter(pk=admin.pk).update(role=Membership.Role.MEMBER)
        return lock(org_id)

    monkeypatch.setattr(members, "lock_organization", demoted_meanwhile)

    response = make(client_for(admin.user))

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert not ApiKey.objects.exists()


# --- the list ----------------------------------------------------------------------


def test_the_list_is_newest_first_without_revoked_keys_unless_asked(api, erp):
    first, _ = create_api_key("member", name="first")
    revoked, _ = create_api_key("member", name="revoked", revoked_at=Now())
    expired, _ = create_api_key(
        "lead",
        team=erp,
        name="expired",
        created_at=Now() - timedelta(days=2),
        expires_at=Now() - timedelta(days=1),
    )
    newest, _ = create_api_key("admin", name="newest")
    ApiKey.objects.filter(pk=first.pk).update(created_at=Now() - timedelta(hours=1))

    names = [k["name"] for k in api.get("/api-keys/").json()["results"]]
    with_revoked = api.get("/api-keys/", {"revoked": "true"}).json()["results"]

    assert names == ["newest", "first", "expired"]
    assert [k["name"] for k in with_revoked] == [
        "newest",
        "revoked",
        "first",
        "expired",
    ]


def test_the_list_names_the_creator(api, membership):
    create_api_key("member")

    (listed,) = api.get("/api-keys/").json()["results"]

    assert listed["created_by"] == {"id": membership.pk, "email": membership.user.email}


def test_a_key_whose_creator_is_gone_is_still_listed_and_revocable(api):
    stored, _ = create_api_key("member", created_by_id=987654)

    (listed,) = api.get("/api-keys/").json()["results"]

    assert (listed["id"], listed["created_by"]) == (stored.pk, None)
    assert api.delete(f"/api-keys/{stored.pk}/").status_code == 204


def test_revoked_must_be_a_boolean(api):
    response = api.get("/api-keys/", {"revoked": "maybe"})

    assert (response.status_code, response.json()) == (
        400,
        {"revoked": ["Must be a valid boolean."]},
    )


@pytest.mark.parametrize("count", [1, 20])
def test_the_list_costs_the_same_queries_however_many_keys(
    api, erp, count, django_assert_num_queries
):
    for n in range(count):
        leaver = person(f"leaver-{n}@example.com", Membership.Role.MEMBER)
        create_api_key("member", team=erp if n % 2 else None, created_by=leaver)
        if n % 3:
            Membership.objects.filter(pk=leaver.pk).update(
                removed_at=Now(), user=None, former_user=leaver.user
            )
    api.get("/api-keys/")

    with django_assert_num_queries(4):
        assert len(api.get("/api-keys/").json()["results"]) == count


# --- revoking ----------------------------------------------------------------------


def test_revoking_sets_revoked_at_once_and_logs_it_once(api, caplog):
    stored, _ = create_api_key("member")
    caplog.set_level(logging.INFO)

    first = api.delete(f"/api-keys/{stored.pk}/")
    stored.refresh_from_db()
    revoked_at = stored.revoked_at
    again = api.delete(f"/api-keys/{stored.pk}/")
    stored.refresh_from_db()

    assert (first.status_code, again.status_code) == (204, 204)
    assert revoked_at is not None and stored.revoked_at == revoked_at
    lines = [r for r in caplog.records if r.getMessage().startswith("api_key_revoked")]
    assert len(lines) == 1
    assert lines[0].api_key_id == stored.pk


def test_revoking_an_expired_key_sets_revoked_at(api):
    stored, _ = create_api_key(
        "member",
        created_at=Now() - timedelta(days=2),
        expires_at=Now() - timedelta(days=1),
    )

    assert api.delete(f"/api-keys/{stored.pk}/").status_code == 204
    stored.refresh_from_db()
    assert stored.revoked_at is not None


def test_an_unknown_key_or_another_organizations_is_404(api, globex):
    with globex:
        other, _ = create_api_key("member", created_by=None)
    ApiKey.objects.filter(pk=other.pk).delete()

    for pk in (other.pk, 999999):
        response = api.delete(f"/api-keys/{pk}/")
        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"API key {pk} not found."},
        )
    with globex:
        assert ApiKey.objects.get(pk=other.pk).revoked_at is None
