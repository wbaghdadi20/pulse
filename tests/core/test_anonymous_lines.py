"""What one request nobody authenticated can write to the api's log: a little,
whatever it sends. The log keeps the newest 100 MB, so long lines would push out the
others sooner (SECURITY.md, In the logs and in CI)."""

import json
import logging
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import pytest
from django.conf import settings
from django.urls import get_resolver

from core.logs import CALLER_TEXT_LIMIT, CallerTextFilter, shortened
from orgs.models import Organization
from tests.written_log import Written

LONG = "\x01" * 1300
# As docs/OPERATIONS.md and SECURITY.md say.
MAX_WRITTEN = 1000


def sizes(written: Written) -> list[int]:
    return [len(line) + 1 for line in written.stream.getvalue().splitlines()]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/nowhere", {}, 404),
        ("/" + LONG, {}, 404),
        ("/" + "\U0001f600" * 300, {}, 404),
        ("/t/nobody/" + LONG, {}, 404),
        ("/me/" + "x" * 4000, {}, 404),
        ("/monitors/", {}, 401),
        ("/health", {"HTTP_HOST": "a" * 8000}, 400),
        ("/health", {"HTTP_HOST": "\x01" * 8000}, 400),
        ("/" + LONG, {"HTTP_X_REQUEST_ID": "i" * 64}, 404),
    ],
)
def test_an_anonymous_request_writes_little(anon, written, path, headers, status):
    response = anon.get(quote(path), **headers)

    assert response.status_code == status
    assert sum(sizes(written)) <= MAX_WRITTEN, written.lines()


@pytest.mark.django_db
def test_nor_does_one_that_names_an_organization(anon, written):
    """Its lines carry the organization's id and slug as well."""
    slug = "s" * Organization._meta.get_field("slug").max_length
    Organization.objects.filter(slug="acme").update(slug=slug)

    response = anon.get(f"/t/{slug}/{quote(LONG)}", HTTP_X_REQUEST_ID="i" * 64)

    assert response.status_code == 404
    assert {line["organization"] for line in written.lines()} == {slug}
    assert sum(sizes(written)) <= MAX_WRITTEN


@pytest.mark.django_db
def test_a_refused_host_is_still_named(anon, written):
    anon.get("/health", HTTP_HOST="pulse.example.net")

    assert "Invalid HTTP_HOST header: 'pulse.example.net'" in "".join(
        written.messages()
    )


def test_gunicorns_line_about_a_malformed_request_is_short(written):
    log = logging.getLogger("gunicorn.error")
    log.addHandler(written.handler)
    try:
        log.warning("Invalid request from ip=203.0.113.7: " + LONG)
    finally:
        log.removeHandler(written.handler)

    (size,) = sizes(written)
    assert size <= MAX_WRITTEN


@pytest.mark.parametrize("text", [LONG, "x" * 4000, "\\" * 200, "\U0001f600" * 129])
def test_a_shortened_text_says_how_long_it_was_and_stays_as_it_is(text):
    short = shortened(text)

    assert short.endswith(f"... ({len(text)} characters)")
    assert len(json.dumps(short)) - 2 <= CALLER_TEXT_LIMIT
    assert shortened(short) == short


def routes(resolver: Any, before: str = "/") -> Iterator[str]:
    for each in resolver.url_patterns:
        path = before + str(each.pattern)
        if hasattr(each, "url_patterns"):
            yield from routes(each, path)
        else:
            yield path


def test_every_route_is_logged_whole():
    """In both lines: Django's puts a reason before the path."""
    longest = {
        "<str:slug>": "s" * Organization._meta.get_field("slug").max_length,
        "<int:pk>": "9" * 19,
        "<int:membership_id>": "9" * 19,
        "<uuid:session_id>": "f" * 36,
    }
    paths = [
        *routes(get_resolver(settings.PUBLIC_SCHEMA_URLCONF)),
        *routes(get_resolver(settings.ROOT_URLCONF), "/t/<str:slug>/"),
    ]
    assert len(paths) > 50
    for path in paths:
        for parameter, value in longest.items():
            path = path.replace(parameter, value)
        assert "<" not in path
        line = f"Internal Server Error: {path}"
        assert shortened(line) == line


def test_a_server_error_keeps_its_traceback(written):
    log = logging.getLogger("django.request")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        log.error("%s: %s", "Internal Server Error", "/me", exc_info=True)

    (line,) = written.lines()
    assert line["message"] == "Internal Server Error: /me"
    assert "RuntimeError: boom" in line["exc_info"]


def test_the_filter_is_on_the_real_handler(written):
    assert any(isinstance(each, CallerTextFilter) for each in written.handler.filters)
