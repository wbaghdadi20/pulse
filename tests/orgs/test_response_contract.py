"""The response contract of every /t/<slug>/ URL, checked in this order (the API
description, config/api_description.py):

1. an unknown slug: 404 for everyone, token or not;
2. the status API of an existing organization: 200 without a token;
3. anything else with no token or an invalid one, an API key's included: 401;
4. a valid token that is not an active member there: 404;
5. inside, a member whose roles do not allow a change: 403 role_not_allowed, after
   the 404 of what is not there and the 400 of an invalid body.

Every route against these rows: tests/orgs/test_every_route.py."""

from datetime import timedelta

import pytest
from django.db.models.functions import Now
from rest_framework.test import APIClient

from accounts.models import User
from orgs.models import Membership
from tests.conftest import (
    create_api_key,
    create_monitor,
    create_team,
    delete_with_events,
    membership_of,
    token_for,
)

pytestmark = pytest.mark.django_db

NOT_FOUND = {"detail": "Not found."}
NO_TOKEN = {"detail": "Authentication credentials were not provided."}
BAD_TOKEN = {"detail": "Invalid or expired token."}
STATUS_PATHS = ["/status", "/status/live"]


def caller(token: str | None) -> APIClient:
    client = APIClient()
    if token is not None:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


@pytest.fixture
def gina(globex) -> Membership:
    """A member of globex only."""
    return membership_of(User.objects.create_user("gina@example.com"), globex)


@pytest.fixture
def member_token(membership) -> str:
    return token_for(membership.user)


@pytest.fixture
def outsider_token(gina) -> str:
    return token_for(gina.user)


# Row 1: an unknown slug


@pytest.mark.parametrize("token", ["member", "outsider", "invalid", None])
@pytest.mark.parametrize("path", ["/monitors/", "/monitors/1/", *STATUS_PATHS])
def test_an_unknown_slug_is_a_404_for_everyone(
    member_token, outsider_token, token, path
):
    sent = {"member": member_token, "outsider": outsider_token, "invalid": "x.y.z"}

    response = caller(sent.get(token or "")).get(f"/t/nosuch{path}")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)


@pytest.mark.parametrize("slug", ["ACME", "a", "Not_A_Slug", "-acme"])
def test_a_slug_that_cannot_exist_is_a_404_without_a_query(
    member_token, slug, django_assert_num_queries
):
    with django_assert_num_queries(0):
        response = caller(member_token).get(f"/t/{slug}/monitors/")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)


def test_a_well_formed_unknown_slug_costs_one_query(django_assert_num_queries):
    """Not remembered, and not rate limited yet (ARCHITECTURE.md, known limits)."""
    with django_assert_num_queries(2):  # SET public (tests start in acme), the lookup
        assert caller(None).get("/t/nosuch/monitors/").status_code == 404


# Row 2: the status API


@pytest.mark.parametrize("token", ["member", "outsider", "invalid", None])
@pytest.mark.parametrize("path", STATUS_PATHS)
def test_the_status_api_answers_everyone(member_token, outsider_token, token, path):
    sent = {"member": member_token, "outsider": outsider_token, "invalid": "x.y.z"}

    assert caller(sent.get(token or "")).get(f"/t/acme{path}").status_code == 200


# Row 3: no token, or an invalid one


def test_no_token_is_a_401(acme):
    response = caller(None).get("/t/acme/monitors/")

    assert (response.status_code, response.json()) == (401, NO_TOKEN)


def test_an_invalid_token_is_a_401(acme):
    response = caller("x.y.z").get("/t/acme/monitors/")

    assert (response.status_code, response.json()) == (401, BAD_TOKEN)


def test_the_token_of_an_account_deleted_since_login_is_a_401_inside_and_outside_t(
    user, member_token
):
    delete_with_events(user)

    for path in ("/t/acme/monitors/", "/me/organizations"):
        response = caller(member_token).get(path)
        assert (response.status_code, response.json()) == (401, BAD_TOKEN), path


def answer(response) -> tuple[int, bytes, dict[str, str]]:
    headers = {k: v for k, v in response.headers.items() if k != "X-Request-ID"}
    return response.status_code, response.content, headers


@pytest.mark.parametrize("which", ["revoked", "expired", "mistyped", "globex's"])
@pytest.mark.parametrize("path", ["/t/acme/monitors/", "/me/organizations"])
def test_a_key_that_does_not_work_here_is_a_bad_tokens_401(acme, globex, which, path):
    """Status, body and headers, WWW-Authenticate included: which of these a key is
    cannot be told, nor a key from a token."""
    _, revoked = create_api_key(revoked_at=Now())
    _, expired = create_api_key(
        created_at=Now() - timedelta(days=2), expires_at=Now() - timedelta(days=1)
    )
    _, valid = create_api_key()
    with globex:
        _, theirs = create_api_key(created_by=None)
    secret = {
        "revoked": revoked,
        "expired": expired,
        "mistyped": valid[:-1] + ("A" if valid[-1] != "A" else "B"),
        "globex's": theirs,
    }[which]

    assert answer(caller(secret).get(path)) == answer(caller("x.y.z").get(path))
    assert caller(valid).get("/t/acme/monitors/").status_code == 200


# Row 4: a valid token, not a member


def test_a_valid_token_that_is_not_a_member_is_a_404(outsider_token):
    response = caller(outsider_token).get("/t/acme/monitors/")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)


def test_a_member_gets_in(member_token):
    assert caller(member_token).get("/t/acme/monitors/").status_code == 200


# Row 5: a role that does not allow a change


@pytest.fixture
def reader_token(membership) -> str:
    """A member in no team: acme's owner is the default account."""
    reader = User.objects.create_user("reader@example.com")
    membership_of(reader, role=Membership.Role.MEMBER)
    return token_for(reader)


def test_a_change_the_role_does_not_allow_is_a_403_that_names_why(reader_token):
    monitor = create_monitor()

    response = caller(reader_token).patch(
        f"/t/acme/monitors/{monitor.pk}/", {"interval_s": 60}, format="json"
    )

    assert (response.status_code, response.json()) == (
        403,
        {"detail": "Your role does not allow this.", "code": "role_not_allowed"},
    )


def test_what_is_not_there_and_an_invalid_body_come_before_the_role(reader_token):
    monitor = create_monitor()
    client = caller(reader_token)

    missing = client.patch(
        "/t/acme/monitors/999999/", {"interval_s": 60}, format="json"
    )
    invalid = client.patch(
        f"/t/acme/monitors/{monitor.pk}/", {"interval_s": 0}, format="json"
    )

    assert (missing.status_code, invalid.status_code) == (404, 400)


def test_the_same_order_on_a_team(reader_token):
    team = create_team()
    client = caller(reader_token)

    missing = client.patch("/t/acme/teams/999999/", {"name": "x"}, format="json")
    invalid = client.patch(f"/t/acme/teams/{team.pk}/", {"name": ""}, format="json")
    refused = client.patch(f"/t/acme/teams/{team.pk}/", {"name": "x"}, format="json")

    assert (missing.status_code, invalid.status_code) == (404, 400)
    assert refused.status_code == 403


# The order


def test_an_unknown_slug_comes_before_the_status_api(member_token):
    """Row 1 before row 2: no status page for an organization that does not exist."""
    assert caller(member_token).get("/t/nosuch/status").status_code == 404


def test_an_unknown_slug_comes_before_the_token(db):
    """Row 1 before row 3: an invalid token cannot tell existing slugs apart either."""
    assert caller("x.y.z").get("/t/nosuch/monitors/").status_code == 404


def test_the_status_api_comes_before_the_token(acme):
    """Row 2 before row 3: a stale token sent along does not break the status page."""
    assert caller("x.y.z").get("/t/acme/status").status_code == 200


def test_the_token_comes_before_membership(outsider_token, settings):
    """Row 3 before row 4: an expired token of a non-member is a 401, not a 404."""
    settings.PULSE_JWT_TTL_SECONDS = -1
    expired = token_for(User.objects.get(email="gina@example.com"))

    assert caller(expired).get("/t/acme/monitors/").status_code == 401


# The two 404s cannot be told apart


def comparable(response) -> tuple[int, bytes, dict[str, str]]:
    headers = {k: v for k, v in response.headers.items() if k != "X-Request-ID"}
    return response.status_code, response.content, headers


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete", "options"])
@pytest.mark.parametrize("path", ["/monitors/", "/monitors/1/", "/monitors/1/check/"])
def test_a_non_members_404_and_an_unknown_slugs_404_are_the_same_answer(
    outsider_token, method, path
):
    client = caller(outsider_token)

    theirs = getattr(client, method)(f"/t/acme{path}")
    nobodys = getattr(client, method)(f"/t/nosuch{path}")

    assert theirs.status_code == 404
    assert comparable(theirs) == comparable(nobodys)
