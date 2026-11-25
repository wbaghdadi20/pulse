"""CORS on the status API: a page on one of the organization's status_origins may
read /t/<slug>/status from a browser; any other page may not. Curl reads it either
way. That no other endpoint sends CORS headers: tests/orgs/test_every_route.py."""

import pytest
from rest_framework.test import APIClient

from accounts.models import User
from monitors import services, tasks
from monitors.models import Monitor
from orgs.models import Organization
from tests.conftest import create_monitor, membership_of

pytestmark = pytest.mark.django_db

LISTED = "https://acme.example"
ALSO_LISTED = "http://localhost:3000"
NOT_FOUND = {"detail": "Not found."}
PREFLIGHT = {
    "Access-Control-Allow-Origin": LISTED,
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "If-None-Match",
    "Access-Control-Max-Age": "600",
}


@pytest.fixture(autouse=True)
def listed(acme) -> None:
    Organization.objects.filter(pk=acme.pk).update(status_origins=[LISTED, ALSO_LISTED])


@pytest.fixture(autouse=True)
def public_monitor(db) -> None:
    create_monitor(name="acme-web", is_public=True)


def globex_monitor(globex) -> None:
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    with globex:
        create_monitor(gina, name="globex-api", is_public=True)


def status(origin: str | None = None, slug: str = "acme", **headers: str):
    if origin is not None:
        headers["Origin"] = origin
    return APIClient().get(f"/t/{slug}/status", headers=headers)


def preflight(origin: str | None, slug: str = "acme"):
    headers = {"Access-Control-Request-Method": "GET"}
    headers |= {"Access-Control-Request-Headers": "if-none-match"}
    if origin is not None:
        headers["Origin"] = origin
    return APIClient().options(f"/t/{slug}/status", headers=headers)


def cors_headers(response) -> dict[str, str]:
    return {
        name: value
        for name, value in response.headers.items()
        if name.lower().startswith("access-control-")
    }


def varies_on_origin(response) -> bool:
    vary = response.headers.get("Vary", "")
    return "origin" in [part.strip().lower() for part in vary.split(",")]


# A listed origin


@pytest.mark.parametrize("origin", [LISTED, ALSO_LISTED])
def test_a_listed_origin_may_read_the_page_and_its_etag(origin):
    response = status(origin)

    assert response.status_code == 200
    assert cors_headers(response) == {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Expose-Headers": "ETag",
    }
    assert varies_on_origin(response)
    assert response.json()["monitors"][0]["name"] == "acme-web"


def test_a_listed_origin_gets_cors_on_a_304_too():
    etag = status(LISTED).headers["ETag"]

    response = status(LISTED, **{"If-None-Match": etag})

    assert response.status_code == 304
    assert cors_headers(response) == {
        "Access-Control-Allow-Origin": LISTED,
        "Access-Control-Expose-Headers": "ETag",
    }
    assert varies_on_origin(response)
    assert response.headers["ETag"] == etag


def test_a_listed_origin_gets_cors_on_head():
    response = APIClient().head("/t/acme/status", headers={"Origin": LISTED})

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == LISTED


def test_head_gets_cors_on_a_304_from_a_listed_origin_and_none_from_another():
    etag = status(LISTED).headers["ETag"]
    head = APIClient().head

    listed = head("/t/acme/status", headers={"Origin": LISTED, "If-None-Match": etag})
    other = head("/t/acme/status", headers={"Origin": "https://other.example"})

    assert listed.status_code == 304
    assert listed.headers["Access-Control-Allow-Origin"] == LISTED
    assert other.status_code == 200
    assert cors_headers(other) == {}


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete", "trace"])
def test_a_refused_method_varies_on_origin_too_and_sends_no_cors(method):
    response = APIClient().generic(
        method.upper(), "/t/acme/status", headers={"Origin": LISTED}
    )

    assert response.status_code == 405
    assert varies_on_origin(response)
    assert cors_headers(response) == {}


def test_credentials_are_never_allowed():
    for response in (status(LISTED), preflight(LISTED)):
        assert "Access-Control-Allow-Credentials" not in response.headers


def test_a_preflight_from_a_listed_origin_is_a_204_with_what_may_follow():
    response = preflight(LISTED)

    assert response.status_code == 204
    assert response.content == b""
    assert cors_headers(response) == PREFLIGHT
    assert varies_on_origin(response)


# Any other origin, or none


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "https://other.example",
        "null",  # a sandboxed page or a local file
        "https://acme.example.evil.example",
        "https://evil-acme.example",
        "https://acme.example:443",
        "http://acme.example",
        "HTTPS://ACME.EXAMPLE",
        "https://acme.example/",
        "",
    ],
)
def test_any_other_origin_gets_the_page_without_cors(origin):
    response = status(origin)

    assert response.status_code == 200
    assert cors_headers(response) == {}
    assert varies_on_origin(response)
    assert response.json()["monitors"][0]["name"] == "acme-web"


@pytest.mark.parametrize("origin", [None, "https://other.example", "null"])
def test_a_preflight_from_any_other_origin_gets_no_cors_so_the_browser_stops(origin):
    response = preflight(origin)

    assert response.status_code == 204
    assert cors_headers(response) == {}
    assert varies_on_origin(response)


def test_an_origin_another_organization_lists_gets_no_cors(globex):
    globex_monitor(globex)

    response = status(LISTED, slug="globex")

    assert response.status_code == 200
    assert cors_headers(response) == {}
    assert [m["name"] for m in response.json()["monitors"]] == ["globex-api"]
    assert cors_headers(preflight(LISTED, slug="globex")) == {}


@pytest.mark.parametrize("origin", [LISTED, None])
def test_an_unknown_slug_is_a_json_404_without_cors(origin):
    for response in (status(origin, slug="nosuch"), preflight(origin, slug="nosuch")):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND
        assert cors_headers(response) == {}


# The list is read on every request that carries Origin


def test_a_removed_origin_gets_no_cors_from_the_next_request_on(api):
    assert cors_headers(status(ALSO_LISTED)) != {}

    api.patch("/t/acme/", {"status_origins": [LISTED]}, format="json")

    assert cors_headers(status(ALSO_LISTED)) == {}
    assert cors_headers(preflight(ALSO_LISTED)) == {}
    assert status(LISTED).headers["Access-Control-Allow-Origin"] == LISTED


def test_an_added_origin_gets_cors_from_the_next_request_on(api):
    added = "https://status.acme.example"
    assert cors_headers(status(added)) == {}

    api.patch("/t/acme/", {"status_origins": [LISTED, added]}, format="json")

    assert status(added).headers["Access-Control-Allow-Origin"] == added


def test_without_origin_a_cached_page_costs_no_query(django_assert_num_queries):
    status()  # cached now

    with django_assert_num_queries(0):
        assert status().status_code == 200


@pytest.mark.parametrize("origin", [LISTED, "https://other.example"])
def test_with_origin_the_list_costs_one_query_after_the_schema_is_set(
    origin, django_assert_num_queries
):
    etag = status().headers["ETag"]  # cached now

    # SET search_path into acme, then the organization's row.
    with django_assert_num_queries(2):
        status(origin)
    with django_assert_num_queries(2):
        assert status(origin, **{"If-None-Match": etag}).status_code == 304
    with django_assert_num_queries(2):
        preflight(origin)


@pytest.mark.parametrize("origin", ["null", "https://a\x00b", "HTTPS://ACME.EXAMPLE"])
def test_an_origin_that_could_never_be_listed_costs_no_query(
    origin, django_assert_num_queries
):
    status()  # cached now

    with django_assert_num_queries(0):
        response = status(origin)

    assert response.status_code == 200
    assert cors_headers(response) == {}


def test_a_preflight_without_origin_costs_no_query(django_assert_num_queries):
    with django_assert_num_queries(0):
        preflight(None)


# Per organization: the page, its ETag, the live page


@pytest.fixture
def no_alerts(monkeypatch) -> None:
    monkeypatch.setattr(tasks.send_alert, "apply_async", lambda **kwargs: None)


def test_an_incident_in_acme_changes_its_etag_and_leaves_globexs(
    globex, no_alerts, django_capture_on_commit_callbacks
):
    globex_monitor(globex)
    acme_before = status().headers["ETag"]
    globex_before = status(slug="globex").headers["ETag"]

    with django_capture_on_commit_callbacks(execute=True):
        services.open_incident_for(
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
