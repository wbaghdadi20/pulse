"""A request made with an API key: who it is, when it is refused, and what it costs."""

import logging
from datetime import timedelta

import pytest
from django.db import connection
from django.db.models.functions import Now
from django.test.utils import CaptureQueriesContext
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.permissions import RecentPassword
from apikeys import keys
from apikeys.authentication import APIKeyAuthentication, KeyAccess, KeyUser
from apikeys.models import ApiKey
from apikeys.services import usable_key
from core import ratelimit
from orgs.errors import KeyNotAllowed
from tests.apikeys.conftest import failures_counted
from tests.conftest import (
    TenantClient,
    api_key_creator_problems,
    client_with_key,
    create_api_key,
    schema_of,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("one_key_minute")]
INVALID = {"detail": "Invalid or expired token."}


def changed(secret: str, position: int = 20) -> str:
    other = "0" if secret[position] != "0" else "1"
    return secret[:position] + other + secret[position + 1 :]


def well_formed_unknown() -> str:
    return keys.generate()


def assert_invalid(response) -> None:
    assert response.status_code == 401
    assert response.json() == INVALID
    assert response.headers["WWW-Authenticate"] == "Bearer"


def statements(made: CaptureQueriesContext) -> list[str]:
    """The queries made, without the middleware's SET search_path."""
    return [
        q["sql"]
        for q in made.captured_queries
        if not q["sql"].startswith("SET search_path")
    ]


def tables_read(made: CaptureQueriesContext) -> list[str]:
    """Which table each query reads, in order: a 401 or 429 under a slug also reads
    its organization, to answer 404 if it is deleted (docs/adr/0061)."""
    return [q.split(" FROM ")[1].split()[0].strip('"') for q in statements(made)]


class Spy:
    """Stands in for the rate-limit cache and records every call made to it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        self.calls.append(name)
        raise AssertionError(f"the rate-limit cache was asked for {name}")


def test_a_valid_key_is_let_in_as_its_key(acme):
    stored, secret = create_api_key("member")

    response = client_with_key(secret).get("/monitors/")

    assert response.status_code == 200
    request = APIRequestFactory().get(
        "/t/acme/monitors/", HTTP_AUTHORIZATION=f"Bearer {secret}"
    )
    request.tenant_schema = schema_of("acme")  # type: ignore[attr-defined]  # as the middleware

    user, access = APIKeyAuthentication().authenticate(Request(request))  # type: ignore[misc]
    assert user == KeyUser(stored.pk)
    assert user.is_authenticated and not user.is_anonymous
    assert isinstance(access, KeyAccess)
    assert (access.key.pk, access.organization) == (stored.pk, acme)
    assert api_key_creator_problems() == []


def test_every_line_of_a_key_request_names_the_key(acme, caplog):
    stored, secret = create_api_key("member")
    caplog.set_level(logging.INFO)

    client_with_key(secret).get("/monitors/")

    finished = [r for r in caplog.records if r.getMessage() == "request finished"]
    assert len(finished) == 1
    assert (finished[0].api_key_id, finished[0].api_key_prefix) == (
        stored.pk,
        stored.prefix,
    )


def test_a_persons_lines_name_no_key(api, caplog):
    caplog.set_level(logging.INFO)

    api.get("/monitors/")

    assert not any(hasattr(r, "api_key_id") for r in caplog.records)


def test_a_broken_key_reads_no_key_and_counts_nothing(acme, monkeypatch):
    _, secret = create_api_key("member")
    client = client_with_key(changed(secret))
    client.get("/monitors/")  # the slug is cached from here on
    monkeypatch.setattr(ratelimit, "counters", Spy())

    with CaptureQueriesContext(connection) as made:
        response = client.get("/monitors/")

    assert_invalid(response)
    assert tables_read(made) == ["organizations"]


@pytest.mark.parametrize("state", ["unknown", "revoked", "expired"])
def test_a_key_that_is_not_usable_is_refused_and_counted(acme, state):
    stored, secret = create_api_key("member")
    if state == "unknown":
        secret = well_formed_unknown()
    elif state == "revoked":
        ApiKey.objects.filter(pk=stored.pk).update(revoked_at=Now())
    else:
        ApiKey.objects.filter(pk=stored.pk).update(
            created_at=Now() - timedelta(days=2), expires_at=Now() - timedelta(days=1)
        )
    client = client_with_key(secret)
    client.get("/monitors/")  # the slug is cached from here on

    with CaptureQueriesContext(connection) as made:
        response = client.get("/monitors/")

    assert_invalid(response)
    assert tables_read(made) == ["organizations", "api_keys", "organizations"]
    assert failures_counted() == 2


def test_a_key_answers_as_a_bad_token_does(acme, anon):
    bad_token = TenantClient()
    bad_token.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")

    by_token = bad_token.get("/monitors/")
    by_key = client_with_key(well_formed_unknown()).get("/monitors/")

    assert by_key.status_code == by_token.status_code == 401
    assert by_key.content == by_token.content
    assert by_key.headers["WWW-Authenticate"] == by_token.headers["WWW-Authenticate"]


def test_past_ten_failures_an_address_gets_429_before_any_lookup(acme, settings):
    _, secret = create_api_key("member")
    wrong = client_with_key(well_formed_unknown())
    codes = [wrong.get("/monitors/").status_code for _ in range(10)]

    with CaptureQueriesContext(connection) as made:
        blocked = wrong.get("/monitors/")
        valid_from_here = client_with_key(secret).get("/monitors/")

    assert tables_read(made) == ["organizations", "organizations"]

    assert codes == [401] * settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE
    for response in (blocked, valid_from_here):
        assert response.status_code == 429
        assert response.json() == {
            "detail": "Request was throttled. Expected available in 30 seconds."
        }
        assert response.headers["Retry-After"] == "30"
    elsewhere = client_with_key(secret).get("/monitors/", REMOTE_ADDR="203.0.113.9")
    assert elsewhere.status_code == 200
    assert failures_counted() == 10


def test_the_next_minute_the_address_is_let_in_again(acme, monkeypatch):
    _, secret = create_api_key("member")
    for _ in range(10):
        client_with_key(well_formed_unknown()).get("/monitors/")
    assert client_with_key(secret).get("/monitors/").status_code == 429

    later = ratelimit.peek_or_in_process.func  # type: ignore[attr-defined]
    monkeypatch.setattr(
        ratelimit,
        "peek_or_in_process",
        lambda key, limit: later(key, limit, 1_800_000_090),
    )

    assert client_with_key(secret).get("/monitors/").status_code == 200


def test_broken_keys_count_nothing(acme):
    wrong = client_with_key(changed(keys.generate()))

    codes = {wrong.get("/monitors/").status_code for _ in range(50)}

    assert codes == {401}
    assert failures_counted() is None


def test_the_limit_on_failures_is_a_setting(acme, settings):
    settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE = 2
    wrong = client_with_key(well_formed_unknown())

    codes = [wrong.get("/monitors/").status_code for _ in range(3)]

    assert codes == [401, 401, 429]


def test_another_organizations_key_is_unknown_here(acme, globex):
    with globex:
        _, secret = create_api_key("admin", created_by=None)

    assert_invalid(client_with_key(secret, "acme").get("/monitors/"))
    assert client_with_key(secret, "globex").get("/monitors/").status_code == 200


@pytest.mark.parametrize("path", ["/me/organizations", "/me/sessions", "/logout"])
def test_a_key_is_refused_outside_an_organization_before_any_work(
    acme, path, monkeypatch, django_assert_num_queries
):
    _, secret = create_api_key("admin")
    monkeypatch.setattr(ratelimit, "counters", Spy())

    with django_assert_num_queries(0):
        client = client_with_key(secret)
        response = client.post(path) if path == "/logout" else client.get(path)

    assert_invalid(response)


@pytest.mark.parametrize(
    "header",
    ["Bearer {key} extra", "Bearer {key}{key}", "Bearer {key}é"],
    ids=["two credentials", "too long", "not ascii"],
)
def test_a_header_that_is_not_one_key_is_refused(acme, header):
    _, secret = create_api_key("admin")
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=header.format(key=secret))

    assert_invalid(client.get("/monitors/"))


def test_bearer_in_any_case_and_surrounding_spaces_are_accepted(acme):
    _, secret = create_api_key("admin")
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"bearer   {secret}  ")

    assert client.get("/monitors/").status_code == 200


def last_used(stored: ApiKey):
    stored.refresh_from_db()
    return stored.last_used_at


def database_now():
    with connection.cursor() as cursor:
        cursor.execute("SELECT now()")
        return cursor.fetchone()[0]


def test_last_used_at_is_written_at_most_once_a_minute(acme):
    stored, secret = create_api_key("member")
    client = client_with_key(secret)

    client.get("/monitors/")
    first = last_used(stored)
    assert first is not None

    ten_seconds_ago = database_now() - timedelta(seconds=10)
    ApiKey.objects.filter(pk=stored.pk).update(last_used_at=ten_seconds_ago)
    client.get("/monitors/")
    assert last_used(stored) == ten_seconds_ago

    a_minute_ago = database_now() - timedelta(seconds=61)
    ApiKey.objects.filter(pk=stored.pk).update(last_used_at=a_minute_ago)
    client.get("/monitors/")
    assert last_used(stored) > a_minute_ago


def test_a_key_used_within_the_minute_costs_no_write(acme):
    _, secret = create_api_key("member")
    with CaptureQueriesContext(connection) as first:
        usable_key(secret, "127.0.0.1")
    with CaptureQueriesContext(connection) as again:
        usable_key(secret, "127.0.0.1")

    assert [q.split()[0] for q in statements(first)] == ["SELECT", "SELECT", "UPDATE"]
    assert [q.split()[0] for q in statements(again)] == ["SELECT", "SELECT"]


def test_a_key_is_never_asked_for_a_recent_password(acme):
    stored, secret = create_api_key("admin")
    request = APIRequestFactory().post(
        "/t/acme/", HTTP_AUTHORIZATION=f"Bearer {secret}"
    )
    request.tenant_schema = schema_of("acme")  # type: ignore[attr-defined]  # as the middleware
    drf_request = Request(request, authenticators=[APIKeyAuthentication()])

    with pytest.raises(KeyNotAllowed):
        RecentPassword().has_permission(drf_request, None)  # type: ignore[arg-type]
