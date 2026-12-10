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
from core.deprecation import ATTRIBUTE, Deprecation, deprecated
from monitors.views import MonitorDetailView
from orgs.views import MyOrganizationsView
from tests.conftest import membership_of, token_for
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
    assert getattr(Old.get, ATTRIBUTE) == getattr(Old.delete, ATTRIBUTE) == NOTICE


def test_a_notice_under_90_days_is_refused():
    with pytest.raises(ValueError, match="90 days"):
        deprecated(since=date(2027, 1, 4), sunset=date(2027, 4, 3), link=LINK)

    assert Deprecation(since=date(2027, 1, 4), sunset=date(2027, 4, 4), link=LINK)
