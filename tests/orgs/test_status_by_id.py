"""/s/<organization_id>/status and /status/live: an organization's status page at the
address that never changes (docs/adr/0033). The same page as /t/<slug>/, and nothing
else of the organization. After a purge: tests/orgs/test_organization_purge.py."""

import uuid
from typing import Any
from unittest.mock import Mock

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver
from rest_framework.test import APIClient

from accounts.models import User
from monitors import incident_rules, status_page
from monitors.models import Monitor
from orgs import lookup, middleware
from orgs.models import Organization
from tests.conftest import (
    create_monitor,
    mark_deleted,
    mark_restored,
    membership_of,
    token_for,
)

pytestmark = pytest.mark.django_db

NOT_FOUND = {"detail": "Not found."}
ORIGIN = {"Origin": "https://status.acme.example"}
STATUS_PATHS = ["/status", "/status/live"]
METHODS = ["get", "head", "options", "post", "put", "patch", "delete", "trace"]


def stable(org: Organization, path: str = "/status") -> str:
    return f"/s/{org.public_id}{path}"


def ask(path: str, method: str = "get", **headers: str) -> Any:
    return APIClient().generic(method.upper(), path, headers=ORIGIN | headers)


def answer(response: Any) -> tuple[int, bytes, dict[str, str]]:
    headers = {k: v for k, v in response.headers.items() if k != "X-Request-ID"}
    return response.status_code, response.content, headers


def cors_headers(response: Any) -> set[str]:
    return {h for h in response.headers if h.lower().startswith("access-control-")}


@pytest.fixture(autouse=True)
def public_monitors(globex) -> None:
    create_monitor(name="acme-web", is_public=True)
    create_monitor(name="acme-private", is_public=False)
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    with globex:
        create_monitor(gina, name="globex-api", is_public=True)


# One page at two addresses


@pytest.mark.parametrize("method", METHODS)
def test_both_addresses_give_the_same_answer_to_every_method(acme, method):
    ask("/t/acme/status")  # cached: a page built anew has its own generated_at

    by_id, by_slug = ask(stable(acme), method), ask("/t/acme/status", method)

    assert answer(by_id) == answer(by_slug)
    assert by_id.headers["Access-Control-Allow-Origin"] == "*"


def test_it_shows_the_organizations_public_monitors_only(acme, globex):
    def names(org: Organization) -> list[str]:
        return [m["name"] for m in ask(stable(org)).json()["monitors"]]

    assert names(acme) == ["acme-web"]
    assert names(globex) == ["globex-api"]


@pytest.mark.parametrize("first", ["by id", "by slug"])
def test_the_page_is_built_once_and_each_etag_is_a_304_at_the_other_address(
    acme, monkeypatch, first
):
    builds = Mock(wraps=status_page.build_status_page)
    monkeypatch.setattr(status_page, "build_status_page", builds)
    addresses = [stable(acme), "/t/acme/status"]
    if first == "by slug":
        addresses.reverse()

    etags = [ask(address).headers["ETag"] for address in addresses]

    assert etags[0] == etags[1]
    for address in addresses:
        assert ask(address, **{"If-None-Match": etags[0]}).status_code == 304
    assert builds.call_count == 1


def test_an_incident_changes_both_of_acmes_etags_and_neither_of_globexs(
    acme, globex, django_capture_on_commit_callbacks
):
    addresses = [stable(acme), "/t/acme/status", stable(globex), "/t/globex/status"]
    before = [ask(address).headers["ETag"] for address in addresses]

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.open_incident_for(
            Monitor.objects.get(name="acme-web"), cause="3 failed checks in a row"
        )

    after = [ask(address).headers["ETag"] for address in addresses]
    assert after[0] == after[1] != before[0]
    assert after[2:] == before[2:]


def test_each_live_page_asks_the_address_it_was_opened_at(acme):
    for page in (stable(acme), "/t/acme/status"):
        response = ask(f"{page}/live")

        assert response.status_code == 200
        html = response.content.decode()
        assert f'fetch("{page}"' in html.replace("\\u002D", "-")
        assert f'href="{page}"' in html
        assert cors_headers(response) == set()


# Nothing else is there


def test_only_the_status_routes_are_served_by_id():
    routes = get_resolver(django_settings.STATUS_URLCONF).url_patterns

    assert [str(route.pattern) for route in routes] == [
        "s/<uuid:organization_id>/status",
        "s/<uuid:organization_id>/status/live",
    ]


@pytest.mark.parametrize(
    "path", ["", "/", "/monitors/", "/members", "/status/", "/status/live/", "/nope"]
)
def test_another_path_by_id_is_a_404_with_no_query_even_for_a_member(
    acme, membership, django_assert_num_queries, path
):
    member = APIClient()
    member.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(membership.user)}")

    with django_assert_num_queries(0):
        response = member.get(stable(acme, path), headers=ORIGIN)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert cors_headers(response) == set()


@pytest.mark.parametrize("path", STATUS_PATHS)
@pytest.mark.parametrize(
    "spelled",
    [
        lambda public_id: str(public_id).upper(),
        lambda public_id: f"{{{public_id}}}",
        lambda public_id: public_id.hex,
        lambda public_id: f"urn:uuid:{public_id}",
        lambda public_id: f"{public_id}0",
        lambda public_id: f"{public_id}%0A",
        lambda public_id: "acme",
        lambda public_id: "",
    ],
    ids=["uppercase", "braces", "hex", "urn", "longer", "newline", "slug", "empty"],
)
def test_an_id_spelled_another_way_is_a_404_with_no_query(
    acme, django_assert_num_queries, spelled, path
):
    # One that has a letter, so that uppercase is another spelling.
    assert str(acme.public_id).upper() != str(acme.public_id)

    with django_assert_num_queries(0):
        response = ask(f"/s/{spelled(acme.public_id)}{path}")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert cors_headers(response) == set()


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("path", STATUS_PATHS)
def test_an_unknown_id_and_the_public_rows_answer_as_an_unknown_slug(path, method):
    public_row = Organization.objects.get(slug="public")
    unknown_slug = answer(ask(f"/t/nosuch{path}", method))

    assert unknown_slug[0] == 404
    assert answer(ask(f"/s/{uuid.uuid4()}{path}", method)) == unknown_slug
    assert answer(ask(stable(public_row, path), method)) == unknown_slug


# A deleted organization, in a process that served it before


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("path", STATUS_PATHS)
def test_once_deleted_it_answers_as_an_unknown_slug(acme, path, method):
    assert ask(stable(acme, path)).status_code == 200
    assert str(acme.public_id) in middleware._known_by_id
    cache.clear()  # the marker a deletion leaves: test_status_page.py

    mark_deleted(acme)

    ours, unknown = ask(stable(acme, path), method), ask(f"/t/nosuch{path}", method)
    assert answer(ours) == answer(unknown)


def test_once_deleted_a_refused_csrf_token_answers_as_an_unknown_slug(acme):
    assert ask(stable(acme)).status_code == 200
    mark_deleted(acme)
    client = Client(enforce_csrf_checks=True)

    ours = client.post(stable(acme, "/status/live"))

    assert answer(ours) == answer(client.post("/t/nosuch/status/live"))


@pytest.mark.parametrize("cookie", [None, "bad!", "a" * 32], ids=str)
@pytest.mark.parametrize("path", STATUS_PATHS)
@pytest.mark.parametrize("method", ["get", "post"])
def test_a_csrf_cookie_never_tells_a_deleted_organization_from_an_unknown_one(
    acme, cookie, path, method
):
    """Django replaces a malformed one on the way out, once past the middleware."""

    def refused(prefix: str) -> tuple[int, bytes, dict[str, str]]:
        client = Client(enforce_csrf_checks=True)
        if cookie is not None:
            client.cookies["csrftoken"] = cookie
        response = getattr(client, method)(f"{prefix}{path}")
        assert response.status_code == 404
        assert not response.cookies
        return answer(response)

    prefixes = [f"/s/{acme.public_id}", "/t/acme"]
    for prefix in prefixes:
        assert ask(f"{prefix}{path}").status_code == 200  # remembered
    mark_deleted(acme)
    cache.clear()

    unknown = refused("/t/nosuch")
    assert refused(f"/s/{uuid.uuid4()}") == unknown
    for prefix in prefixes:
        assert refused(prefix) == unknown


@pytest.mark.parametrize("path", STATUS_PATHS)
def test_no_status_page_sets_a_cookie(acme, path):
    for prefix in (f"/s/{acme.public_id}", "/t/acme"):
        client = Client()
        client.cookies["csrftoken"] = "bad!"
        response = client.get(f"{prefix}{path}")

        assert response.status_code == 200
        assert not response.cookies
        assert "Cookie" not in response.headers.get("Vary", "")


def test_once_restored_it_answers_again(acme):
    mark_deleted(acme)
    assert ask(stable(acme)).status_code == 404
    cache.clear()

    mark_restored(acme)

    assert ask(stable(acme)).status_code == 200


# What it costs, and what a process remembers


def test_a_cached_page_costs_no_query(acme, django_assert_num_queries):
    etag = ask(stable(acme)).headers["ETag"]

    with django_assert_num_queries(0):
        assert ask(stable(acme)).status_code == 200
        assert ask(stable(acme), **{"If-None-Match": etag}).status_code == 304
        assert ask(stable(acme), "options").status_code == 204
        assert ask(stable(acme, "/status/live")).status_code == 200


def test_an_unknown_id_costs_what_an_unknown_slug_costs_and_is_not_remembered():
    def cost(path: str) -> int:
        with CaptureQueriesContext(connection) as made:
            assert ask(path).status_code == 404
        return len(made)

    assert cost(f"/s/{uuid.uuid4()}/status") == cost("/t/nosuch/status")
    assert middleware._known_by_id == {}


def test_an_id_is_read_again_once_its_entry_is_too_old(acme, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(middleware, "clock", lambda: now)
    ask(stable(acme))
    look_up = Mock(wraps=lookup.routable_by_public_id)
    monkeypatch.setattr(lookup, "routable_by_public_id", look_up)

    now += middleware.SLUG_CACHE_SECONDS - 1
    ask(stable(acme))
    assert look_up.call_count == 0
    now += 1
    ask(stable(acme))
    ask(stable(acme))
    look_up.assert_called_once_with(acme.public_id)


def test_every_organization_is_served_with_one_urlconf(acme, globex):
    """Django keeps a resolver for every URLconf object, for ever."""
    ask(stable(acme))
    ask(stable(globex))

    urlconfs = {tenant.urlconf for tenant in middleware._known_by_id.values()}
    assert urlconfs == {django_settings.STATUS_URLCONF}
