"""A monitor's availability target: none by default, from 90 to 99.999 with at most
three decimals, set by whoever may change the monitor, and held by Postgres too. The
team's: tests/teams/test_team_admin.py; the audit entries: tests/audit."""

from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from rest_framework.test import APIClient

from accounts.models import User
from core.db import violated_constraint
from monitors.models import Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db

CONSTRAINT = "ck_monitor_availability_target_range"


def stored_target(monitor: Monitor) -> Decimal | None:
    return Monitor.objects.values_list("availability_target", flat=True).get(
        pk=monitor.pk
    )


def person(email: str) -> Membership:
    return membership_of(User.objects.create_user(email), role=Membership.Role.MEMBER)


def as_(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)


def test_a_new_monitor_has_no_target(api):
    response = api.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    assert response.json()["availability_target"] is None
    assert Monitor.objects.get().availability_target is None


def test_a_monitor_is_created_with_a_target(api):
    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "availability_target": 99.5}, format="json"
    )

    assert response.status_code == 201
    assert response.json()["availability_target"] == "99.500"
    assert Monitor.objects.get().availability_target == Decimal("99.5")


@pytest.mark.parametrize("sent", [99.9, "99.9", "99.900"])
def test_a_target_is_set_and_read_back_with_three_decimals(api, monitor, sent):
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"availability_target": sent}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["availability_target"] == "99.900"
    assert stored_target(monitor) == Decimal("99.900")
    shown = api.get(f"/monitors/{monitor.pk}/").json()
    assert shown["availability_target"] == "99.900"


@pytest.mark.parametrize("sent", [90, "99.999"])
def test_the_bounds_are_allowed(api, monitor, sent):
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"availability_target": sent}, format="json"
    )

    assert response.status_code == 200
    assert stored_target(monitor) == Decimal(str(sent))


def test_null_clears_the_target(api):
    monitor = create_monitor(availability_target=Decimal("99.9"))

    response = api.patch(
        f"/monitors/{monitor.pk}/", {"availability_target": None}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["availability_target"] is None
    assert stored_target(monitor) is None


@pytest.mark.parametrize(
    ("sent", "error"),
    [
        (89.999, "Ensure this value is greater than or equal to 90."),
        (100, "Ensure this value is less than or equal to 99.999."),
        ("99.9999", "Ensure that there are no more than 3 decimal places."),
        ("abc", "A valid number is required."),
        (True, "A valid number is required."),
    ],
)
def test_a_target_out_of_range_is_refused_and_changes_nothing(
    api, monitor, sent, error
):
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"availability_target": sent}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {"availability_target": [error]}
    assert stored_target(monitor) is None


def test_a_member_of_the_monitors_team_sets_its_target(db):
    carol = person("carol@example.com")
    monitor = create_monitor(team=create_team(people={carol: TeamRole.MEMBER}))

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": "99.5"}, format="json"
    )

    assert response.status_code == 200
    assert stored_target(monitor) == Decimal("99.5")


def test_a_member_of_another_team_may_not_set_it(db):
    carol = person("carol@example.com")
    create_team("Apps", people={carol: TeamRole.LEAD})
    monitor = create_monitor(team=create_team())

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": "99.5"}, format="json"
    )

    assert response.status_code == 403
    assert response.json()["code"] == "role_not_allowed"
    assert stored_target(monitor) is None


def test_an_out_of_range_target_is_400_before_the_role_is_judged(db):
    carol = person("carol@example.com")
    monitor = create_monitor(team=create_team())

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": 100}, format="json"
    )

    assert response.status_code == 400


def test_a_key_that_may_change_the_monitor_sets_its_target(db):
    team = create_team()
    monitor = create_monitor(team=team)
    _, secret = create_api_key("member", team=team)

    response = client_with_key(secret).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": "99.9"}, format="json"
    )

    assert response.status_code == 200
    assert stored_target(monitor) == Decimal("99.9")


@pytest.mark.parametrize("value", [Decimal("89.999"), Decimal("100")])
def test_postgres_refuses_a_target_out_of_range_from_any_writer(monitor, value):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        Monitor.objects.filter(pk=monitor.pk).update(availability_target=value)

    assert violated_constraint(caught.value) == CONSTRAINT
    assert stored_target(monitor) is None
