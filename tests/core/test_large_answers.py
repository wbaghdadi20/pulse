"""An answer the proxy cannot take at once keeps an API process until its client has read
it (docs/adr/0053, "Slow clients"): it takes a place while it is sent. gunicorn sends an
answer, then calls its close(), in a `finally`: here a test does."""

import logging
import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection
from django.http import HttpResponse, StreamingHttpResponse
from django.http.response import HttpResponseBase
from django.test import RequestFactory

from core import large_answers, places
from core.large_answers import LARGE_ANSWER_BYTES, LargeAnswerMiddleware
from tests.conftest import create_monitor

pytestmark = pytest.mark.django_db

CADDYFILE = Path(__file__).parents[2] / "deploy" / "Caddyfile"


@pytest.fixture(autouse=True)
def two_processes(settings) -> None:
    settings.WEB_CONCURRENCY = 2


@contextmanager
def another_session() -> Iterator[psycopg.Connection]:
    with psycopg.connect(**connection.get_connection_params(), autocommit=True) as c:
        yield c
        # Closing alone frees them only once Postgres notices, too late for the next line.
        c.execute("SELECT pg_advisory_unlock_all()")


def place_is_free() -> bool:
    with another_session() as other:
        row = other.execute(
            "SELECT pg_try_advisory_lock(%s, 0)", [places.PROCESS_LOCK]
        ).fetchone()
    assert row is not None
    return bool(row[0])


@contextmanager
def place_taken() -> Iterator[None]:
    with another_session() as other:
        other.execute("SELECT pg_advisory_lock(%s, 0)", [places.PROCESS_LOCK])
        yield


def answered(view: Callable[..., HttpResponseBase]) -> Any:
    return LargeAnswerMiddleware(view)(RequestFactory().get("/"))


def of(size: int) -> Callable[..., HttpResponse]:
    return lambda request: HttpResponse(b"x" * size)


def test_a_large_answer_keeps_a_place_until_it_is_closed():
    answer = answered(of(LARGE_ANSWER_BYTES + 1))
    assert answer.status_code == 200 and not place_is_free()

    answer.close()

    assert place_is_free()


def test_an_answer_the_proxy_takes_at_once_needs_none():
    with place_taken():
        assert answered(of(LARGE_ANSWER_BYTES)).status_code == 200
    answered(of(LARGE_ANSWER_BYTES))
    assert place_is_free()


def test_a_streamed_answer_counts_as_large_whatever_its_length():
    with place_taken():
        refused = answered(lambda request: StreamingHttpResponse([b"x"]))
    assert refused.status_code == 429 and not refused.streaming

    answer = answered(lambda request: StreamingHttpResponse([b"x"]))
    assert answer.status_code == 200 and not place_is_free()


def test_with_no_place_it_is_a_429_and_one_log_line(caplog):
    with place_taken(), caplog.at_level(logging.INFO, logger="core.places"):
        refused = answered(of(LARGE_ANSWER_BYTES + 1))

    assert refused.status_code == 429
    assert refused["Retry-After"] == "5"
    assert refused["Content-Type"] == "application/json"
    assert b'"limit":"large_answers_at_once"' in refused.content
    (line,) = [r for r in caplog.records if r.name == "core.places"]
    assert line.getMessage() == "large_answer_refused"
    assert (line.limit, line.place) == ("large_answers_at_once", "process")


def test_the_place_is_kept_while_gunicorn_waits_for_the_proxy(monkeypatch):
    waited = []
    monkeypatch.setattr(
        large_answers,
        "close_graceful",
        lambda socket: waited.append((socket, place_is_free())),
    )
    request = RequestFactory().get("/")
    request.META["gunicorn.socket"] = "a socket"
    answer = LargeAnswerMiddleware(of(LARGE_ANSWER_BYTES + 1))(request)
    assert waited == []

    answer.close()

    assert waited == [("a socket", False)] and place_is_free()


def test_a_view_that_raises_takes_no_place():
    def broken(request: object) -> HttpResponse:
        raise RuntimeError

    with pytest.raises(RuntimeError):
        answered(broken)
    assert place_is_free()


def test_a_large_status_page_is_read_from_any_website_and_so_is_its_429(
    anon, monkeypatch
):
    monkeypatch.setattr(large_answers, "LARGE_ANSWER_BYTES", 100)
    create_monitor(is_public=True)
    page = anon.get("/status")
    assert page.status_code == 200 and place_is_free()

    with place_taken():
        refused = anon.get("/status")
        unchanged = anon.get("/status", HTTP_IF_NONE_MATCH=page["ETag"])

    assert refused.status_code == 429
    assert refused.json()["detail"].startswith("Request was throttled.")
    assert refused["Access-Control-Allow-Origin"] == "*"
    assert "Retry-After" in refused["Access-Control-Expose-Headers"]
    assert "ETag" not in refused and refused["Cache-Control"] == "no-store"
    assert unchanged.status_code == 304


def test_the_connection_is_closed_only_after_the_place_is_given_back(monkeypatch):
    """All of Django, as gunicorn calls it, in a thread for a connection of its own:
    request_finished, which closes it, comes after the place."""
    monkeypatch.setattr(large_answers, "LARGE_ANSWER_BYTES", 10)

    def request() -> list[bool]:
        environ = RequestFactory().get("/health").environ
        answer = WSGIHandler()(environ, lambda status, headers, exc_info=None: bytes)
        sent = b"".join(answer) != b""
        seen = [sent, place_is_free(), connection.connection is None]
        answer.close()
        return [*seen, place_is_free(), connection.connection is None]

    with ThreadPoolExecutor(1) as thread:
        assert thread.submit(request).result() == [True, False, False, True, True]


def test_the_proxy_takes_every_answer_that_needs_no_place():
    """Its headers too, which Pulse keeps to a few hundred bytes."""
    buffers = re.findall(r"response_buffers (\d+)MiB", CADDYFILE.read_text())
    assert CADDYFILE.read_text().count("reverse_proxy") == len(buffers) + 1  # a comment
    assert LARGE_ANSWER_BYTES + 64 * 1024 <= min(map(int, buffers)) * 1024 * 1024
