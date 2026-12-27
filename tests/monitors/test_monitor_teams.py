"""A monitor's team, or none: required when a monitor is created (null allowed), in
every answer with the monitor's contact, and a filter of the list."""

import pytest
from django.db import IntegrityError, connection, transaction

from core.db import violated_constraint
from monitors import services
from monitors.models import Monitor
from monitors.serializers import MonitorSerializer
from orgs.policy import Actor, SecondFactor
from teams.models import Team
from tests.conftest import (
    MONITOR_PAYLOAD,
    contact_problems,
    create_monitor,
    create_team,
)

pytestmark = pytest.mark.django_db

UNKNOWN = {"team_id": ["No team of this organization has this id."]}


def created(api, **fields):
    return api.post("/monitors/", {**MONITOR_PAYLOAD, **fields}, format="json")


# --- creating -----------------------------------------------------------------------


def test_a_monitor_cannot_be_created_without_saying_its_team(api):
    body = {k: v for k, v in MONITOR_PAYLOAD.items() if k != "team_id"}

    response = api.post("/monitors/", body, format="json")

    assert (response.status_code, response.json()) == (
        400,
        {"team_id": ["This field is required."]},
    )
    assert not Monitor.objects.exists()


def test_null_creates_the_organizations_own_monitor(api, membership, user):
    response = created(api, team_id=None)

    assert response.status_code == 201
    assert response.json()["team"] is None
    assert response.json()["contact"] == {"id": membership.pk, "email": user.email}
    stored = Monitor.objects.get()
    assert (stored.team, stored.contact) == (None, membership)
    assert contact_problems() == []


def test_a_team_of_the_organization_is_the_monitors_team(api, team):
    response = created(api, team_id=team.pk)

    assert response.status_code == 201
    assert response.json()["team"] == {"id": team.pk, "name": "ERP"}
    assert Monitor.objects.get().team == team


@pytest.mark.parametrize("team_id", [999_999, 0, -1, 2**63, 10**30])
def test_an_id_that_is_no_team_here_is_a_400_on_team_id(api, team, team_id):
    response = created(api, team_id=team_id)

    assert (response.status_code, response.json()) == (400, UNKNOWN)
    assert not Monitor.objects.exists()


def test_another_organizations_team_is_no_team_here(api, globex):
    with globex:
        theirs = Team.objects.create(name="globex-team")
    assert not Team.objects.filter(pk=theirs.pk).exists()

    assert created(api, team_id=theirs.pk).json() == UNKNOWN


def test_team_id_must_be_a_number_or_null(api):
    response = created(api, team_id="ERP")

    assert (response.status_code, response.json()) == (
        400,
        {"team_id": ["A valid integer is required."]},
    )


def test_a_team_deleted_after_it_was_read_fails_the_insert_not_the_commit(
    api, monkeypatch
):
    """The team foreign key is checked at the INSERT, inside the test's transaction
    that never commits: deferred to the commit, the monitor would be saved."""
    gone = Team(pk=999_999, name="gone")
    monkeypatch.setattr(services, "given_team", lambda pk, field: gone)

    response = created(api, team_id=gone.pk)

    assert (response.status_code, response.json()) == (400, UNKNOWN)
    assert not Monitor.objects.exists()


def test_only_the_team_foreign_key_is_checked_at_once(team, membership):
    """A check naming no monitor is still refused at the commit only, as before."""
    services.create_monitor(
        Actor.of(membership, SecondFactor.PROVEN),
        {**MONITOR_PAYLOAD, "team_id": team.pk},
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO checks (monitor_id, checked_at, outcome, latency_ms)"
            " VALUES (999999, now(), 'up', 1)"
        )

    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    assert str(violated_constraint(caught.value)).startswith("checks_monitor_id")
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM checks WHERE monitor_id = 999999")


# --- answers ------------------------------------------------------------------------


def test_every_answer_carries_the_team_and_the_contact(api, membership, user, team):
    in_team = create_monitor(name="in a team", team=team)
    create_monitor(name="in none")
    expected = {
        "in a team": {"id": team.pk, "name": "ERP"},
        "in none": None,
    }

    listed = api.get("/monitors/").json()["results"]
    one = api.get(f"/monitors/{in_team.pk}/").json()
    changed = api.patch(f"/monitors/{in_team.pk}/", {"interval_s": 60}).json()

    assert {row["name"]: row["team"] for row in listed} == expected
    assert one["team"] == changed["team"] == expected["in a team"]
    contact = {"id": membership.pk, "email": user.email}
    assert [row["contact"] for row in listed] == [contact, contact]
    assert one["contact"] == changed["contact"] == contact


def test_a_monitor_with_no_contact_shows_null(db):
    """No API call reaches one yet: the answer as the serializer gives it."""
    create_monitor(None, name="nobody's")

    shown = MonitorSerializer(Monitor.objects.get(), context={"unrouted": set()}).data

    assert (shown["team"], shown["contact"]) == (None, None)


@pytest.mark.parametrize("count", [1, 20])
def test_team_and_contact_come_with_the_monitors_query(
    api, team, django_assert_num_queries, count
):
    """The six of the plain list (tests/monitors/test_latest_check.py)."""
    for n in range(count):
        create_monitor(name=f"m{n}", team=team if n % 2 else None)

    with django_assert_num_queries(6):
        rows = api.get("/monitors/?limit=100").json()["results"]

    assert all(row["contact"]["email"] for row in rows)


# --- the filter ---------------------------------------------------------------------


@pytest.fixture
def three(team) -> dict[str, Monitor]:
    payroll = create_team("Payroll")
    return {
        "erp": create_monitor(name="erp", team=team),
        "payroll": create_monitor(name="payroll", team=payroll),
        "website": create_monitor(name="website"),
    }


@pytest.mark.parametrize("pages", ["", "&after=0"], ids=["offset", "keyset"])
def test_team_lists_that_teams_monitors_and_none_those_in_no_team(
    api, team, three, pages
):
    def names(query: str) -> list[str]:
        return [row["name"] for row in api.get(f"/monitors/{query}").json()["results"]]

    assert names(f"?team={team.pk}{pages}") == ["erp"]
    assert names(f"?team=none{pages}") == ["website"]
    assert names(f"?{pages.lstrip('&')}") == ["erp", "payroll", "website"]


def test_the_count_of_monitors_in_no_team_is_the_filters_count(api, three):
    assert api.get("/monitors/?team=none").json()["count"] == 1


def test_a_team_with_no_monitors_lists_none(api, three):
    empty = create_team("Empty")

    assert api.get(f"/monitors/?team={empty.pk}").json()["count"] == 0


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ("999999", "No team of this organization has this id."),
        ("x", "A team's id, or none."),
        ("", "A team's id, or none."),
        ("9" * 19, "No team of this organization has this id."),
        ("9" * 20, "A team's id, or none."),
        ("9" * 5000, "A team's id, or none."),
        ("None", "A team's id, or none."),
        ("-1", "A team's id, or none."),
    ],
)
def test_a_team_that_is_not_one_is_a_400_on_team(api, value, error):
    response = api.get(f"/monitors/?team={value}")

    assert (response.status_code, response.json()) == (400, {"team": [error]})


@pytest.mark.parametrize("count", [1, 20])
def test_listing_a_teams_monitors_takes_seven_queries_however_many(
    api, team, django_assert_num_queries, count
):
    """The six of the plain list (tests/monitors/test_latest_check.py), and the team
    looked up first: an id that is no team is a 400, not an empty page."""
    for n in range(count):
        create_monitor(name=f"m{n}", team=team)

    with django_assert_num_queries(7):
        rows = api.get(f"/monitors/?team={team.pk}&limit=100").json()["results"]

    assert [row["team"]["name"] for row in rows] == ["ERP"] * count
