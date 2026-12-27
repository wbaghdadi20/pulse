"""A deleted organization answers every /t/<slug>/ request as an unknown slug does:
same status, body and headers, to every caller, from the deletion's commit on, in a
process whose slug cache still holds it (docs/adr/0061). The cache keeps acme's
entry fresh in every test: it is the process that served it before."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.conf import settings as django_settings
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from apikeys import keys
from apikeys.models import ApiKey
from orgs import middleware
from orgs.models import Membership
from tests.conftest import (
    create_api_key,
    mark_deleted,
    mark_restored,
    membership_of,
    token_for,
)

pytestmark = pytest.mark.django_db

PATHS = ["/", "/monitors/", "/monitors/1/", "/status", "/status/live", "/no/such/"]
# As before deleted organizations existed: the member's join reads the organization's
# row already.
MEMBER_MONITORS_QUERIES = 3
# One more than then: whether a route takes every alert (docs/adr/0070).
MEMBER_ORGANIZATION_QUERIES = 4
CALLERS = [
    "member",
    "outsider",
    "none",
    "malformed",
    "expired",
    "key",
    "mistyped key",
    "unknown key",
    "key over the limit",
]


# The address that used up its limit on unknown keys; the others send from the test
# client's own.
OVER_THE_LIMIT = "203.0.113.9"


def caller(token: str | None, address: str = "127.0.0.1") -> APIClient:
    client = APIClient(REMOTE_ADDR=address)
    if token is not None:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def answer(response) -> tuple[int, bytes, dict[str, str]]:
    headers = {k: v for k, v in response.headers.items() if k != "X-Request-ID"}
    return response.status_code, response.content, headers


@pytest.fixture
def member(acme) -> Membership:
    return membership_of(User.objects.create_user("member@example.com"), acme)


@pytest.fixture
def tokens(member, globex, settings, one_clock_minute) -> dict[str, str | None]:
    settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE = 1
    outsider = membership_of(User.objects.create_user("outsider@example.com"), globex)
    _, key = create_api_key()
    assert member.user and outsider.user
    sent = {
        "member": token_for(member.user),
        "outsider": token_for(outsider.user),
        "none": None,
        "malformed": "x.y.z",
        "expired": token_for(member.user, now=timezone.now() - timedelta(days=1)),
        "key": key,
        "mistyped key": key[:20] + ("0" if key[20] != "0" else "1") + key[21:],
        "unknown key": keys.generate(),
    }
    # One unknown key from an address uses up its limit: any key it sends next is a
    # 429, before any lookup.
    unknown = keys.generate()
    assert caller(unknown, OVER_THE_LIMIT).get("/t/acme/monitors/").status_code == 401
    assert caller(key, OVER_THE_LIMIT).get("/t/acme/monitors/").status_code == 429
    sent["key over the limit"] = key
    return sent


def client_of(who: str, tokens: dict[str, str | None]) -> APIClient:
    if who == "key over the limit":
        return caller(tokens[who], OVER_THE_LIMIT)
    return caller(tokens[who])


@pytest.fixture
def deleted(acme, tokens):
    assert caller(tokens["member"]).get("/t/acme/monitors/").status_code == 200
    assert "acme" in middleware._known, "the slug is cached before the deletion"
    return mark_deleted(acme)


@pytest.mark.parametrize("who", CALLERS)
@pytest.mark.parametrize("path", PATHS)
def test_every_url_answers_as_an_unknown_slug(deleted, tokens, who, path):
    client = client_of(who, tokens)

    assert answer(client.get(f"/t/acme{path}")) == answer(
        client.get(f"/t/nosuch{path}")
    )


@pytest.mark.parametrize("method", ["options", "post", "delete"])
@pytest.mark.parametrize("path", ["/", "/status", "/status/live"])
def test_other_methods_answer_as_an_unknown_slug(deleted, tokens, method, path):
    client = caller(None)

    ours = getattr(client, method)(f"/t/acme{path}")
    theirs = getattr(client, method)(f"/t/nosuch{path}")

    assert answer(ours) == answer(theirs)


# Answered by Django's middleware, before any view: a refused CSRF token and the
# redirect to the path with its slash.


def test_a_refused_csrf_token_answers_as_an_unknown_slug(deleted):
    client = Client(enforce_csrf_checks=True)

    ours = client.post("/t/acme/status/live")
    theirs = client.post("/t/nosuch/status/live")

    assert answer(ours) == answer(theirs)


@pytest.mark.parametrize("path", ["", "/monitors"])
def test_a_path_without_its_slash_answers_as_an_unknown_slug(deleted, tokens, path):
    client = caller(tokens["member"])

    ours = client.get(f"/t/acme{path}")
    theirs = client.get(f"/t/nosuch{path}")

    assert answer(ours) == answer(theirs)


@pytest.mark.parametrize("path", ["/status", "/status/live"])
def test_a_status_answer_from_the_marker_costs_no_query(
    deleted, path, django_assert_num_queries
):
    assert caller(None).get(f"/t/acme{path}").status_code == 404  # the miss adds it

    with django_assert_num_queries(0):
        assert caller(None).get(f"/t/acme{path}").status_code == 404


def test_an_active_organizations_path_without_its_slash_still_redirects(acme):
    response = caller(None).get("/t/acme/monitors")

    assert response.status_code == 301
    assert response.headers["Location"] == "/t/acme/monitors/"


def test_a_key_of_a_deleted_organization_is_not_marked_used(deleted, tokens):
    ApiKey.objects.update(last_used_at=None)

    caller(tokens["key"]).get("/t/acme/monitors/")

    assert not ApiKey.objects.filter(last_used_at__isnull=False).exists()


@pytest.mark.parametrize("who", ["member", "key", "unknown key"])
def test_no_table_of_a_deleted_organization_is_read(deleted, tokens, who):
    with CaptureQueriesContext(connection) as made:
        client_of(who, tokens).get("/t/acme/monitors/")

    read = {
        q["sql"].split(" FROM ")[1].split()[0].strip('"')
        for q in made.captured_queries
        if q["sql"].startswith("SELECT")
    }
    assert not read & tenant_tables()


def tenant_tables() -> set[str]:
    return {
        model._meta.db_table
        for label in django_settings.TENANT_APPS
        for model in apps.get_app_config(label).get_models()
    }


@pytest.mark.parametrize("who", ["member", "key"])
def test_once_restored_it_answers_as_before(deleted, tokens, who):
    mark_restored(deleted)

    assert client_of(who, tokens).get("/t/acme/monitors/").status_code == 200
    assert caller(None).get("/t/acme/status").status_code == 200


def test_a_401_of_an_active_organization_stays_a_401(acme):
    response = caller("x.y.z").get("/t/acme/monitors/")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


# What an answer costs (criterion: no query more for a member).


def test_a_members_request_costs_no_query_more(acme, tokens, django_assert_num_queries):
    client = caller(tokens["member"])
    client.get("/t/acme/monitors/")  # the slug and the template's state, as warmed

    with django_assert_num_queries(MEMBER_MONITORS_QUERIES):
        assert client.get("/t/acme/monitors/").status_code == 200
    with django_assert_num_queries(MEMBER_ORGANIZATION_QUERIES):
        assert client.get("/t/acme/").status_code == 200


def test_a_cached_status_page_costs_no_query(acme, django_assert_num_queries):
    caller(None).get("/t/acme/status")

    with django_assert_num_queries(0):
        assert caller(None).get("/t/acme/status").status_code == 200
