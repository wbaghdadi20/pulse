"""A deprecated operation: Deprecation, Sunset and Link on its answers below 400,
deprecated and x-sunset in the schema (docs/adr/0041)."""

from datetime import date

import pytest
from django.urls import path
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from core.deprecation import ATTRIBUTE, Deprecation, deprecated, deprecated_parameters
from core.openapi import PulseSchemaGenerator
from monitors.views import MonitorDetailView
from orgs.views import MyOrganizationsView
from tests.conftest import client_with_key, create_api_key, membership_of, token_for
from tests.orgs.test_response_contract import caller, comparable

pytestmark = pytest.mark.django_db

LINK = "https://pulse.example.com/docs#monitors"
NOTICE = Deprecation(since=date(2027, 1, 4), sunset=date(2027, 6, 1), link=LINK)
HEADERS = {
    # 2027-01-04T00:00:00Z
    "Deprecation": "@1799020800",
    "Sunset": "Tue, 01 Jun 2027 00:00:00 GMT",
    "Link": f'<{LINK}>; rel="deprecation"',
}


@pytest.fixture
def monitor_get_deprecated(monkeypatch) -> None:
    monkeypatch.setattr(
        MonitorDetailView.get, "pulse_deprecation", NOTICE, raising=False
    )


def deprecation_headers(response) -> dict[str, str]:
    return {
        name: response.headers[name] for name in HEADERS if name in response.headers
    }


def test_a_deprecated_operation_answers_deprecation_sunset_and_link(
    api, monitor, monitor_get_deprecated
):
    response = api.get(f"/t/acme/monitors/{monitor.pk}/")

    assert response.status_code == 200
    assert deprecation_headers(response) == HEADERS


def test_a_deprecated_public_operation_answers_them_too(api, monkeypatch):
    monkeypatch.setattr(
        MyOrganizationsView.get, "pulse_deprecation", NOTICE, raising=False
    )

    response = api.get("/me/organizations")

    assert response.status_code == 200
    assert deprecation_headers(response) == HEADERS


def test_head_of_a_deprecated_get_carries_the_headers(
    api, monitor, monitor_get_deprecated
):
    response = api.head(f"/t/acme/monitors/{monitor.pk}/")

    assert response.status_code == 200
    assert deprecation_headers(response) == HEADERS


def test_options_carries_none(api, monitor, monitor_get_deprecated):
    response = api.options(f"/t/acme/monitors/{monitor.pk}/")

    assert response.status_code == 200
    assert deprecation_headers(response) == {}


def test_other_methods_of_the_path_carry_none(api, monitor, monitor_get_deprecated):
    response = api.patch(
        f"/t/acme/monitors/{monitor.pk}/", {"name": "renamed"}, format="json"
    )

    assert response.status_code == 200
    assert deprecation_headers(response) == {}


def test_an_error_answer_carries_none(
    api, monitor, monkeypatch, monitor_get_deprecated
):
    monkeypatch.setattr(
        MonitorDetailView.patch, "pulse_deprecation", NOTICE, raising=False
    )

    invalid = api.patch(
        f"/t/acme/monitors/{monitor.pk}/", {"interval_s": -1}, format="json"
    )
    missing = api.get("/t/acme/monitors/999999/")

    assert (invalid.status_code, deprecation_headers(invalid)) == (400, {})
    assert (missing.status_code, deprecation_headers(missing)) == (404, {})


def test_a_deprecated_route_answers_a_non_member_as_an_unknown_slug(
    globex, monitor, monitor_get_deprecated
):
    gina = User.objects.create_user("gina@example.com")
    membership_of(gina, globex)
    client = caller(token_for(gina))

    theirs = client.get(f"/t/acme/monitors/{monitor.pk}/")
    nobodys = client.get(f"/t/nosuch/monitors/{monitor.pk}/")

    assert theirs.status_code == 404
    assert comparable(theirs) == comparable(nobodys)


def test_a_link_header_already_set_is_kept(
    api, monitor, monkeypatch, monitor_get_deprecated
):
    real = MonitorDetailView.get

    def linked(self, request, pk):
        response = real(self, request, pk)
        response["Link"] = '<https://example.com/next>; rel="next"'
        return response

    setattr(linked, ATTRIBUTE, NOTICE)
    monkeypatch.setattr(MonitorDetailView, "get", linked)

    response = api.get(f"/t/acme/monitors/{monitor.pk}/")

    assert response.headers["Link"] == (
        f'<https://example.com/next>; rel="next", <{LINK}>; rel="deprecation"'
    )


class Old(APIView):
    @deprecated(since=date(2027, 1, 4), sunset=date(2027, 6, 1), link=LINK)
    @extend_schema(operation_id="old_inner", responses={204: None})
    def get(self, request: Request) -> Response:
        return Response(status=204)

    @extend_schema(operation_id="old_outer", responses={204: None})
    @deprecated(since=date(2027, 1, 4), sunset=date(2027, 6, 1), link=LINK)
    def delete(self, request: Request) -> Response:
        return Response(status=204)

    @extend_schema(operation_id="old_kept", responses={204: None})
    def put(self, request: Request) -> Response:
        return Response(status=204)

    @deprecated(since=date(2027, 1, 4), link=LINK)
    @extend_schema(operation_id="old_no_sunset", responses={204: None})
    def patch(self, request: Request) -> Response:
        return Response(status=204)


def test_the_schema_marks_it_deprecated_with_its_sunset():
    schema = SchemaGenerator(patterns=[path("old", Old.as_view())]).get_schema(
        request=None, public=True
    )

    operations = schema["paths"]["/old"]
    for method, operation_id in (("get", "old_inner"), ("delete", "old_outer")):
        assert operations[method]["operationId"] == operation_id
        assert operations[method]["deprecated"] is True
        assert operations[method]["x-sunset"] == "2027-06-01"
    assert "deprecated" not in operations["put"]
    assert operations["patch"]["deprecated"] is True
    assert "x-sunset" not in operations["patch"]
    assert getattr(Old.get, ATTRIBUTE) == getattr(Old.delete, ATTRIBUTE) == NOTICE


class Unannounced(APIView):
    @extend_schema(request=None, responses={204: None}, deprecated=True)
    def get(self, request: Request) -> Response:
        return Response(status=204)

    @extend_schema(
        request=None, responses={204: None}, extensions={"x-sunset": "2027-01-05"}
    )
    def delete(self, request: Request) -> Response:
        return Response(status=204)

    @extend_schema(
        request=None, responses={204: None}, extensions={"x-sunset": "2027-01-05"}
    )
    @deprecated(since=date(2027, 1, 4), sunset=date(2027, 6, 1), link=LINK)
    def put(self, request: Request) -> Response:
        return Response(status=204)


def not_through_the_helper(generator: SchemaGenerator) -> list[str]:
    """The operations whose schema says deprecated, or a sunset, that
    core.deprecation did not give them: their answers would carry no such header, and
    nothing would hold the 90 days."""
    schema = generator.get_schema(request=None, public=True)
    found = []
    for route, _, method, view in generator._get_paths_and_endpoints():
        # Not there: a route left out of the schema (/schema, /docs).
        operation = schema["paths"].get(route, {}).get(method.lower(), {})
        notice = getattr(getattr(view, method.lower()), ATTRIBUTE, None)
        sunset = notice.sunset.isoformat() if notice and notice.sunset else None
        if (operation.get("deprecated", False), operation.get("x-sunset")) != (
            notice is not None,
            sunset,
        ):
            found.append(f"{method} {route}")
    return found


def test_a_deprecation_written_without_the_helper_is_found():
    generator = SchemaGenerator(
        patterns=[path("old", Old.as_view()), path("bare", Unannounced.as_view())]
    )

    assert sorted(not_through_the_helper(generator)) == [
        "DELETE /bare",
        "GET /bare",
        "PUT /bare",
    ]


def test_every_deprecated_operation_goes_through_the_helper():
    assert not_through_the_helper(PulseSchemaGenerator()) == []


def test_before_its_removal_is_decided_there_is_no_sunset(api, monitor, monkeypatch):
    undecided = Deprecation(since=date(2027, 1, 4), link=LINK)
    monkeypatch.setattr(MonitorDetailView.get, ATTRIBUTE, undecided, raising=False)

    response = api.get(f"/t/acme/monitors/{monitor.pk}/")

    assert deprecation_headers(response) == {
        "Deprecation": HEADERS["Deprecation"],
        "Link": HEADERS["Link"],
    }


# --- measured -------------------------------------------------------------------


def use_lines(caplog) -> list[dict[str, object]]:
    return [
        {
            key: r.__dict__.get(key)
            for key in ("route", "method", "membership_id", "parameter")
        }
        | {"message": r.getMessage()}
        for r in caplog.records
        if r.name == "core.deprecation"
    ]


def test_each_use_is_logged_with_its_route_and_member(
    api, monitor, membership, monitor_get_deprecated, caplog
):
    caplog.set_level("INFO", logger="core.deprecation")

    api.get(f"/t/acme/monitors/{monitor.pk}/")
    api.get("/t/acme/monitors/999999/")

    line = {
        "route": "t/<slug>/monitors/<int:pk>/",
        "method": "GET",
        "membership_id": membership.pk,
        "parameter": None,
        "message": "deprecated operation used",
    }
    assert use_lines(caplog) == [line, line]


def test_a_use_with_an_api_key_names_the_key_never_its_secret(
    monitor, monitor_get_deprecated, caplog
):
    stored, secret = create_api_key("member")
    caplog.set_level("INFO", logger="core.deprecation")

    response = client_with_key(secret).get(f"/monitors/{monitor.pk}/")

    assert response.status_code == 200
    (line,) = [r for r in caplog.records if r.name == "core.deprecation"]
    assert (line.api_key_id, line.api_key_prefix) == (stored.pk, stored.prefix)
    assert line.__dict__.get("membership_id") is None
    assert secret not in repr(line.__dict__)


def test_a_caller_without_a_valid_token_is_not_counted(
    client, monitor, monitor_get_deprecated, caplog
):
    caplog.set_level("INFO", logger="core.deprecation")

    assert client.get(f"/t/acme/monitors/{monitor.pk}/").status_code == 401
    client.get(
        f"/t/acme/monitors/{monitor.pk}/", HTTP_AUTHORIZATION="Bearer not-a-token"
    )

    assert use_lines(caplog) == []


def test_an_operation_not_deprecated_logs_nothing(api, monitor, caplog):
    caplog.set_level("INFO", logger="core.deprecation")

    api.get(f"/t/acme/monitors/{monitor.pk}/")

    assert use_lines(caplog) == []


def test_a_deprecated_parameter_sent_is_logged(api, monitor, monkeypatch, caplog):
    caplog.set_level("INFO", logger="core.deprecation")
    monkeypatch.setattr(
        MonitorDetailView,
        "patch",
        deprecated_parameters("name", "legacy")(MonitorDetailView.patch),
    )

    api.patch(f"/t/acme/monitors/{monitor.pk}/", {"name": "x"}, format="json")
    api.patch(f"/t/acme/monitors/{monitor.pk}/?legacy=1", {}, format="json")
    api.patch(f"/t/acme/monitors/{monitor.pk}/", {"interval_s": 60}, format="json")

    assert [(line["parameter"], line["message"]) for line in use_lines(caplog)] == [
        ("name", "deprecated parameter used"),
        ("legacy", "deprecated parameter used"),
    ]


def test_watching_a_parameter_keeps_the_order_of_answers(api, monkeypatch):
    """A bad body sent to a monitor that does not exist is still its 404."""
    monkeypatch.setattr(
        MonitorDetailView,
        "patch",
        deprecated_parameters("name")(MonitorDetailView.patch),
    )

    response = api.generic(
        "PATCH",
        "/t/acme/monitors/999999/",
        "{not json",
        content_type="application/json",
    )

    assert response.status_code == 404


def test_a_notice_under_90_days_is_refused():
    with pytest.raises(ValueError, match="90 days"):
        deprecated(since=date(2027, 1, 4), sunset=date(2027, 4, 3), link=LINK)

    assert Deprecation(since=date(2027, 1, 4), sunset=date(2027, 4, 4), link=LINK)
