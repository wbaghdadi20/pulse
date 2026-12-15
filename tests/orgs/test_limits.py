"""Every limit an organization has, read through orgs.limits (docs/adr/0039)."""

import dataclasses
from typing import get_args

import pytest
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from core.errors import LimitReached
from core.exception_handler import exception_handler
from orgs import limits
from orgs.limits import LimitName, Limits

pytestmark = pytest.mark.django_db


def test_the_names_are_the_fields():
    assert set(get_args(LimitName)) == {f.name for f in dataclasses.fields(Limits)}


def test_every_organization_has_the_defaults_today(acme, globex):
    assert limits.limits_of(acme) == limits.limits_of(globex) == Limits()
    assert Limits() == Limits(
        max_api_keys=50,
        api_key_requests_per_minute=120,
        organization_requests_per_minute=600,
        emails_per_hour=100,
        concurrent_deliveries=2,
        deliveries_per_hour=600,
    )


def test_below_the_limit_passes_and_at_it_refuses_naming_it(acme):
    limits.require_below(acme, "max_api_keys", 49)

    with pytest.raises(LimitReached) as reached:
        limits.require_below(acme, "max_api_keys", 50)

    assert (reached.value.limit, reached.value.value) == ("max_api_keys", 50)


def test_a_reached_limit_answers_409_with_its_name_and_value():
    view = APIView()
    view.request = APIRequestFactory().post("/")  # type: ignore[assignment]

    response = exception_handler(LimitReached("max_api_keys", 50), {"view": view})

    assert response is not None
    assert response.status_code == 409
    assert response.data == {
        "detail": "This organization has reached its limit of 50 for max_api_keys.",
        "code": "limit_reached",
        "limit": "max_api_keys",
        "value": 50,
    }
