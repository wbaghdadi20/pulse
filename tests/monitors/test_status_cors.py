"""CORS on the status API: a page on any website may read /t/<slug>/status from a
browser, as curl reads it, because the data is public. No credentials, and no
query for it. That no other endpoint sends CORS headers:
tests/orgs/test_every_route.py."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models import User
from monitors import incident_rules
from monitors.models import Monitor
from tests.conftest import create_monitor, membership_of

pytestmark = pytest.mark.django_db

NOT_FOUND = {"detail": "Not found."}
ANSWER = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Expose-Headers": "ETag, Retry-After",
}
PREFLIGHT = ANSWER | {
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "If-None-Match",
    "Access-Control-Max-Age": "600",
}
# No Origin (curl, a server), a customer's site, any other site, and a sandboxed
# page or a local file: all get the same answer.
ORIGINS = [None, "https://status.acme.example", "https://other.example", "null"]


@pytest.fixture(autouse=True)
def public_monitor(db) -> None:
    create_monitor(name="acme-web", is_public=True)


def globex_monitor(globex) -> None:
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    with globex:
        create_monitor(gina, name="globex-api", is_public=True)


def with_origin(origin: str | None, **headers: str) -> dict[str, str]:
    return headers if origin is None else headers | {"Origin": origin}


def status(origin: str | None = None, slug: str = "acme", **headers: str):
    return APIClient().get(f"/t/{slug}/status", headers=with_origin(origin, **headers))


def head(origin: str | None = None, **headers: str):
    return APIClient().head("/t/acme/status", headers=with_origin(origin, **headers))


def preflight(origin: str | None = None, slug: str = "acme"):
    headers = {
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "if-none-match",
    }
    return APIClient().options(
        f"/t/{slug}/status", headers=with_origin(origin, **headers)
    )


def cors_headers(response) -> dict[str, str]:
    return {
        name: value
        for name, value in response.headers.items()
        if name.lower().startswith("access-control-")
    }


def varies_on_origin(response) -> bool:
    vary = response.headers.get("Vary", "")
    return "origin" in [part.strip().lower() for part in vary.split(",")]


# Every origin, or none, gets the same answer


@pytest.mark.parametrize("origin", ORIGINS)
def test_any_origin_may_read_the_page_and_its_etag(origin):
    response = status(origin)

    assert response.status_code == 200
    assert cors_headers(response) == ANSWER
    assert response.json()["monitors"][0]["name"] == "acme-web"


@pytest.mark.parametrize("origin", ORIGINS)
def test_any_origin_gets_cors_on_a_304_too(origin):
    etag = status().headers["ETag"]

    response = status(origin, **{"If-None-Match": etag})

    assert response.status_code == 304
    assert cors_headers(response) == ANSWER
    assert response.headers["ETag"] == etag


@pytest.mark.parametrize("origin", ORIGINS)
def test_any_origin_gets_cors_on_head_200_and_304(origin):
    etag = status().headers["ETag"]

    fresh = head(origin)
    unchanged = head(origin, **{"If-None-Match": etag})

    assert (fresh.status_code, unchanged.status_code) == (200, 304)
    assert cors_headers(fresh) == cors_headers(unchanged) == ANSWER


@pytest.mark.parametrize("origin", ORIGINS)
def test_a_preflight_is_a_204_that_allows_if_none_match(origin):
    response = preflight(origin)

    assert response.status_code == 204
    assert response.content == b""
    assert cors_headers(response) == PREFLIGHT


def test_the_answer_does_not_depend_on_the_origin_so_it_does_not_vary_on_it():
    etag = status().headers["ETag"]

    for response in (
        status("https://other.example"),
        status("https://other.example", **{"If-None-Match": etag}),
        head("https://other.example"),
        preflight("https://other.example"),
    ):
        assert not varies_on_origin(response)


def test_credentials_are_never_allowed():
    etag = status().headers["ETag"]

    for response in (
        status("https://other.example"),
        status("https://other.example", **{"If-None-Match": etag}),
        head("https://other.example"),
        preflight("https://other.example"),
    ):
        assert "Access-Control-Allow-Credentials" not in response.headers


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete", "trace"])
def test_a_refused_method_is_a_405_a_script_may_read(method):
    response = APIClient().generic(
        method.upper(), "/t/acme/status", headers={"Origin": "https://other.example"}
    )

    assert response.status_code == 405
    assert cors_headers(response) == ANSWER


def test_every_organizations_status_api_answers_the_same_way(globex):
    globex_monitor(globex)

    response = status("https://status.acme.example", slug="globex")

    assert response.status_code == 200
    assert cors_headers(response) == ANSWER
    assert [m["name"] for m in response.json()["monitors"]] == ["globex-api"]
    assert cors_headers(preflight(slug="globex")) == PREFLIGHT


@pytest.mark.parametrize("origin", ["https://other.example", None])
def test_an_unknown_slug_is_a_json_404_without_cors(origin):
    for response in (status(origin, slug="nosuch"), preflight(origin, slug="nosuch")):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND
        assert cors_headers(response) == {}


# CORS costs no query


@pytest.mark.parametrize("origin", ORIGINS)
def test_a_cached_page_costs_no_query_whatever_the_origin(
    origin, django_assert_num_queries
):
    etag = status().headers["ETag"]  # cached now

    with django_assert_num_queries(0):
        assert status(origin).status_code == 200
    with django_assert_num_queries(0):
        assert status(origin, **{"If-None-Match": etag}).status_code == 304
    with django_assert_num_queries(0):
        assert head(origin).status_code == 200


@pytest.mark.parametrize("origin", ORIGINS)
def test_a_preflight_costs_no_query_once_the_page_is_cached(
    origin, django_assert_num_queries
):
    status()

    with django_assert_num_queries(0):
        assert preflight(origin).status_code == 204


def test_a_preflight_before_the_page_reads_only_its_organization():
    """Whether it is deleted (docs/adr/0061): no table of its schema."""
    with CaptureQueriesContext(connection) as made:
        assert preflight().status_code == 204

    reads = [q["sql"] for q in made.captured_queries if q["sql"].startswith("SELECT")]
    assert [sql.split(" FROM ")[1].split()[0] for sql in reads] == ['"organizations"']


# Per organization: the page, its ETag, the live page


def test_an_incident_in_acme_changes_its_etag_and_leaves_globexs(
    globex, django_capture_on_commit_callbacks
):
    globex_monitor(globex)
    acme_before = status().headers["ETag"]
    globex_before = status(slug="globex").headers["ETag"]

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.open_incident_for(
            Monitor.objects.get(name="acme-web"), cause="3 failed checks in a row"
        )

    assert status().headers["ETag"] != acme_before
    assert status().json()["monitors"][0]["state"] == "down"
    assert status(slug="globex").headers["ETag"] == globex_before
    again = status(slug="globex", **{"If-None-Match": globex_before})
    assert again.status_code == 304


def test_each_live_page_asks_its_own_organizations_status_api(globex):
    for slug in ("acme", "globex"):
        response = APIClient().get(f"/t/{slug}/status/live")

        assert response.status_code == 200
        html = response.content.decode()
        assert f'fetch("/t/{slug}/status"' in html
        other = "globex" if slug == "acme" else "acme"
        assert f"/t/{other}/" not in html
        assert "connect-src 'self'" in response.headers["Content-Security-Policy"]
        assert cors_headers(response) == {}
