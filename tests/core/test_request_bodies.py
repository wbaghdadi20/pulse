"""Request bodies are JSON only: a form or multipart body is a 415, malformed JSON a
400, and a request without a body is answered as before."""

import json
from collections.abc import Iterator
from io import BytesIO
from typing import Any
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

import pytest
from django.conf import settings as django_settings
from django.urls import get_resolver
from rest_framework.fields import Field
from rest_framework.views import APIView

from config.celery import PulseApp
from core.json_bodies import MAX_DEPTH, JSONParser, JSONRenderer
from monitors.models import Monitor
from tests.conftest import MONITOR_PAYLOAD, create_api_key, create_monitor

pytestmark = pytest.mark.django_db

FORM = "application/x-www-form-urlencoded"
JSON = "application/json"
MAX_BYTES = 65_536
# A form has no null: an empty value is the nearest.
AS_A_FORM = {**MONITOR_PAYLOAD, "team_id": ""}


def test_a_json_body_is_read(api):
    response = api.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    assert response.json()["name"] == "backend"


def test_a_json_body_with_an_invalid_field_is_the_usual_400_on_that_field(api):
    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "interval_s": 86_401}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "interval_s": ["Ensure this value is less than or equal to 86400."]
    }


def test_malformed_json_is_a_400_with_a_detail(api):
    response = api.post("/monitors/", '{"name": ', content_type=JSON)

    assert response.status_code == 400
    assert response.json()["detail"].startswith("JSON parse error")
    assert not Monitor.objects.exists()


def nested(levels: int, start: str = "[", end: str = "]") -> str:
    return start * levels + end * levels


def padded(size: int) -> str:
    """A valid monitor's body of this many bytes."""
    return json.dumps(MONITOR_PAYLOAD).ljust(size)


def test_the_longest_body_allowed_is_read(api):
    response = api.post("/monitors/", padded(MAX_BYTES), content_type=JSON)

    assert response.status_code == 201


def test_a_longer_body_is_a_413_and_creates_nothing(api, logged):
    response = api.post("/monitors/", padded(MAX_BYTES + 1), content_type=JSON)

    assert response.status_code == 413
    assert response.json() == {"detail": "The request body is over 64 KiB."}
    assert not Monitor.objects.exists()
    assert all("exc_info" not in line for line in logged())


def test_a_body_too_long_counts_against_the_rate_limit(anon, settings):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 1

    answers = [
        anon.post("/login", padded(MAX_BYTES + 1), content_type=JSON) for _ in range(2)
    ]

    assert [answer.status_code for answer in answers] == [413, 429]


def deepest(body: str, start: str = "[", end: str = "]") -> str:
    """`body` with as many levels in place of its %s as the longest body holds."""
    levels = (django_settings.DATA_UPLOAD_MAX_MEMORY_SIZE - len(body)) // (
        len(start) + len(end)
    )
    return body % (start * levels + end * levels)


def test_python_can_read_the_deepest_body():
    """The parser counts the levels after decoding: the size limit alone keeps a body
    under what the decoder can take."""
    json.loads(deepest("%s"))


TOO_DEEP = {"detail": f"JSON parse error - Nested more than {MAX_DEPTH} levels deep"}


@pytest.mark.parametrize("body", ["%s", '{"name": %s}', '{"method": %s}'])
@pytest.mark.parametrize(("start", "end"), [("[", "]"), ('{"a":[', "]}")])
def test_the_deepest_body_is_a_400(api, body, start, end):
    response = api.post("/monitors/", deepest(body, start, end), content_type=JSON)

    assert response.status_code == 400
    assert response.json() == TOO_DEEP


@pytest.mark.parametrize(
    ("levels", "answer"),
    [(MAX_DEPTH - 1, {"name": ["Not a valid string."]}), (MAX_DEPTH, TOO_DEEP)],
)
@pytest.mark.parametrize(("start", "end"), [("[", "]"), ('{"a":', "}")])
def test_the_body_itself_is_the_first_level(api, levels, answer, start, end):
    value = nested(levels - 1, start, end).replace(start + end, start + "[]" + end)

    response = api.patch(
        f"/monitors/{create_monitor().pk}/", f'{{"name": {value}}}', content_type=JSON
    )

    assert response.status_code == 400
    assert response.json() == answer


@pytest.mark.parametrize(
    ("body", "values"),
    [
        ('{"expected_status": {"codes": [%s], "classes": []}}', "1," * 30_000 + "1"),
        ('{"expected_status": {"codes": [], "classes": [%s]}}', "[]," * 20_000 + "[]"),
    ],
    ids=["codes", "classes"],
)
def test_the_fields_do_little_for_a_long_body(api, monkeypatch, body, values):
    """DRF's list field looks at each item before it counts them."""
    looked_at = []
    original = Field.validate_empty_values

    def counted(field, data):
        looked_at.append(field)
        return original(field, data)

    monkeypatch.setattr(Field, "validate_empty_values", counted)

    response = api.post("/monitors/", body % values, content_type=JSON)

    assert response.status_code == 400
    assert len(looked_at) < 50


def test_a_list_too_long_says_so(api):
    status = {"codes": [1] * 21, "classes": []}

    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "expected_status": status}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "expected_status": {
            "codes": ["Ensure this field has no more than 20 elements."]
        }
    }


def test_an_api_keys_deepest_body_is_a_400(anon):
    _, key = create_api_key()

    response = anon.post(
        "/monitors/",
        deepest('{"method": %s}'),
        content_type=JSON,
        HTTP_AUTHORIZATION=f"Bearer {key}",
    )

    assert response.status_code == 400
    assert response.json() == TOO_DEEP


def test_a_strangers_deepest_body_is_a_400_and_counts_against_the_rate_limit(
    anon, settings
):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2

    answers = [
        anon.post("/login", deepest('{"email": %s}'), content_type=JSON)
        for _ in range(3)
    ]

    assert [answer.status_code for answer in answers] == [400, 400, 429]


@pytest.mark.parametrize("charset", ["utf-8", "UTF-8", "utf8", '"utf-8"'])
def test_a_body_that_names_utf_8_is_read(api, charset):
    response = api.post(
        "/monitors/",
        json.dumps({**MONITOR_PAYLOAD, "name": "Zürich"}, ensure_ascii=False).encode(),
        content_type=f"{JSON}; charset={charset}",
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Zürich"


@pytest.mark.parametrize(
    "charset", ["iso-8859-1", "utf-16", "idna", "zlib", "no-such-charset"]
)
def test_a_body_in_another_charset_is_a_400_and_creates_nothing(api, charset):
    response = api.post(
        "/monitors/",
        json.dumps(MONITOR_PAYLOAD),
        content_type=f"{JSON}; charset={charset}",
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "The request body must be in UTF-8."}
    assert not Monitor.objects.exists()


def test_another_charset_counts_against_the_rate_limit(anon, settings):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 1

    answers = [
        anon.post("/login", "{}", content_type=f"{JSON}; charset=iso-8859-1")
        for _ in range(2)
    ]

    assert [answer.status_code for answer in answers] == [400, 429]


# Through the application gunicorn loads: the test client makes Django's own request.
@pytest.mark.parametrize(
    "content_type",
    [
        f"{JSON}; charset=zlib",
        f"{JSON}; charset=undefined",
        f"{JSON}; charset*=no-such-charset''utf-8",
    ],
)
def test_a_query_is_read_whatever_the_content_type_says(content_type, monkeypatch):
    # Importing it bounds the process's Celery app, for every test after this one.
    monkeypatch.setattr(PulseApp, "bound_publishing", lambda self: None)
    from config.wsgi import application

    answered = []

    def start_response(status, headers, exc_info=None):
        answered.append(status)
        return BytesIO().write

    environ = {
        "PATH_INFO": "/health",
        "QUERY_STRING": "a=1",
        "CONTENT_TYPE": content_type,
        "HTTP_HOST": "testserver",
    }
    setup_testing_defaults(environ)

    response = application(environ, start_response)

    assert answered == ["200 OK"]
    assert b"".join(response) == b'{"status":"ok"}'


@pytest.mark.parametrize("field", ["method", "expected_status"])
def test_half_of_a_character_in_a_refused_value_is_a_400_on_its_field(api, field):
    """JSON can spell half of a surrogate pair, and no UTF-8 text can hold it: the
    message that repeats the value writes it as JSON does."""
    half = '"x\\ud800"' if field == "method" else '{"classes": ["x\\ud800"]}'

    response = api.patch(
        f"/monitors/{create_monitor().pk}/",
        f'{{"{field}": {half}}}',
        content_type=JSON,
    )

    assert response.status_code == 400
    assert list(response.json()) == [field]
    assert b"x\\ud800" in response.content


def test_other_text_is_answered_as_it_was_sent(api):
    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "name": "Zürich 😀"}, format="json"
    )

    assert response.status_code == 201
    assert "Zürich 😀".encode() in response.content


def views(resolver: Any) -> Iterator[type[APIView]]:
    for each in resolver.url_patterns:
        if hasattr(each, "url_patterns"):
            yield from views(each)
        elif hasattr(each.callback, "cls"):
            yield each.callback.cls


def test_every_endpoint_reads_and_answers_json_this_way():
    found = [
        view
        for urlconf in (
            django_settings.PUBLIC_SCHEMA_URLCONF,
            django_settings.ROOT_URLCONF,
        )
        for view in views(get_resolver(urlconf))
    ]

    assert len(found) > 30
    for view in found:
        assert list(view.parser_classes) == [JSONParser], view
        if view.__module__ != "core.docs":  # YAML and HTML, which repeat no value
            assert list(view.renderer_classes) == [JSONRenderer], view


def test_a_form_body_is_a_415_and_creates_nothing(api):
    response = api.post("/monitors/", urlencode(AS_A_FORM), content_type=FORM)

    assert response.status_code == 415
    assert response.json() == {"detail": f'Unsupported media type "{FORM}" in request.'}
    assert not Monitor.objects.exists()


def test_a_multipart_body_is_a_415_and_creates_nothing(api):
    response = api.post("/monitors/", AS_A_FORM, format="multipart")

    assert response.status_code == 415
    assert response.json()["detail"].startswith(
        'Unsupported media type "multipart/form-data'
    )
    assert not Monitor.objects.exists()


def test_a_form_login_is_a_415(anon):
    """What `curl -d email=... -d password=...` sends."""
    body = urlencode({"email": "owner@example.com", "password": "x"})

    response = anon.post("/login", body, content_type=FORM)

    assert response.status_code == 415


def test_requests_without_a_body_are_answered_as_before(api, monitor, fake_check):
    assert api.get("/monitors/").status_code == 200
    assert api.get(f"/monitors/{monitor.pk}/").status_code == 200
    assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200
    assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204
