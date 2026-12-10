"""A monitor's contact: who sets it, who steps down, naming it on creation, and the
list of monitors without one. The contact is who to ask, not an access grant
(docs/adr/0035). Each route per role: tests/orgs/test_route_actions.py."""

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from core.logs import ContextFilter
from monitors import incident_rules, services
from monitors.models import Alert, Check, CheckHour, Incident, Monitor
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    contact_problems,
    create_monitor,
    create_team,
    membership_of,
    owner_problems,
    team_member_problems,
)

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}
NO_MEMBER_WITH_EMAIL = {
    "email": ["No active member of this organization has this email."]
}


def not_a_member(pk: int) -> dict[str, list[str]]:
    return {
        "contact_id": [f"Membership {pk} is not an active member of this organization."]
    }


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def as_(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)


def put(caller: Membership, monitor: Monitor, body: dict[str, Any]) -> Any:
    return as_(caller).put(f"/monitors/{monitor.pk}/contact/", body, format="json")


def delete(caller: Membership, monitor: Monitor) -> Any:
    return as_(caller).delete(f"/monitors/{monitor.pk}/contact/")


def contact_of(monitor: Monitor) -> int | None:
    return Monitor.objects.values_list("contact_id", flat=True).get(pk=monitor.pk)


@pytest.fixture(autouse=True)
def rules_hold() -> Iterator[None]:
    yield
    assert contact_problems() == []
    assert team_member_problems() == []
    assert owner_problems() == []


@pytest.fixture
def owner(membership: Membership) -> Membership:
    """The default account, acme's owner, contact of every monitor create_monitor
    makes."""
    return membership


@pytest.fixture
def admin(owner) -> Membership:
    return person("bob@example.com", Membership.Role.ADMIN)


@pytest.fixture
def erin(owner) -> Membership:
    """ERP's lead."""
    return person("erin@example.com")


@pytest.fixture
def dan(owner) -> Membership:
    """A member of ERP."""
    return person("dan@example.com")


@pytest.fixture
def carol(owner) -> Membership:
    """A member of acme in no team."""
    return person("carol@example.com")


@pytest.fixture
def payroll_lead(owner) -> Membership:
    return person("payroll-lead@example.com")


@pytest.fixture
def erp(erin, dan) -> Team:
    return create_team("ERP", {erin: TeamRole.LEAD, dan: TeamRole.MEMBER})


@pytest.fixture
def payroll(payroll_lead) -> Team:
    return create_team("Payroll", {payroll_lead: TeamRole.LEAD})


@pytest.fixture
def erp_login(erp) -> Monitor:
    return create_monitor(name="erp-login", team=erp)


@pytest.fixture
def website(owner) -> Monitor:
    """In no team."""
    return create_monitor(name="website")


# --- setting it ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "by_email"), [("owner", False), ("admin", False), ("erin", True)]
)
def test_the_owner_an_admin_and_the_teams_lead_set_the_contact(
    request, erp_login, carol, who, by_email
):
    body = {"email": "carol@example.com"} if by_email else {"contact_id": carol.pk}
    response = put(request.getfixturevalue(who), erp_login, body)

    assert response.status_code == 200
    assert response.json()["contact"] == {"id": carol.pk, "email": "carol@example.com"}
    assert contact_of(erp_login) == carol.pk


def test_a_lead_who_is_a_member_names_nobody_else_by_id(erp_login, erin, carol, owner):
    """By id, the 200 would hand a lead the email of anyone in the organization."""
    for pk in (carol.pk, owner.pk, 999_999):
        response = put(erin, erp_login, {"contact_id": pk})
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert contact_of(erp_login) == owner.pk


def test_a_lead_who_is_an_admin_names_anyone_by_id(erp_login, erin, carol):
    Membership.objects.filter(pk=erin.pk).update(role=Membership.Role.ADMIN)

    assert put(erin, erp_login, {"contact_id": carol.pk}).status_code == 200
    assert contact_of(erp_login) == carol.pk


@pytest.mark.parametrize("who", ["payroll_lead", "dan", "carol"])
def test_a_lead_of_another_team_a_team_member_and_a_member_in_no_team_may_not(
    request, erp_login, payroll, dan, owner, who
):
    response = put(request.getfixturevalue(who), erp_login, {"contact_id": dan.pk})

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert contact_of(erp_login) == owner.pk


def test_on_a_monitor_in_no_team_an_admin_may_and_a_lead_may_not(
    website, admin, erin, erp, dan
):
    assert put(erin, website, {"contact_id": dan.pk}).status_code == 403
    assert put(admin, website, {"contact_id": dan.pk}).status_code == 200
    assert contact_of(website) == dan.pk


def test_a_lead_names_a_colleague_by_email_in_any_case(erp_login, erin, dan):
    response = put(erin, erp_login, {"email": "  DAN@Example.com "})

    assert response.status_code == 200
    assert contact_of(erp_login) == dan.pk


def test_a_lead_makes_themselves_the_contact(erp_login, erin):
    assert put(erin, erp_login, {"contact_id": erin.pk}).status_code == 200
    assert contact_of(erp_login) == erin.pk


def test_every_email_that_is_no_active_member_answers_the_same(
    erp_login, erin, globex, owner
):
    with globex:
        membership_of(User.objects.create_user("gina@example.com"), globex)
    gone = person("gone@example.com")
    assert gone.user
    gone.user.delete()

    for email in ("nobody@example.com", "gina@example.com", "gone@example.com"):
        response = put(erin, erp_login, {"email": email})
        assert (response.status_code, response.json()) == (400, NO_MEMBER_WITH_EMAIL)
    assert contact_of(erp_login) == owner.pk


def test_any_active_member_may_be_the_contact_in_the_team_or_not(
    erp_login, erin, carol
):
    assert put(erin, erp_login, {"email": "carol@example.com"}).status_code == 200


def test_a_membership_that_is_no_active_member_here_is_a_400(
    erp_login, admin, globex, owner
):
    with globex:
        gina = membership_of(User.objects.create_user("gina@example.com"), globex)

    for pk in (gina.pk, 999_999):
        response = put(admin, erp_login, {"contact_id": pk})
        assert (response.status_code, response.json()) == (400, not_a_member(pk))
    huge = put(admin, erp_login, {"contact_id": 2**70})
    assert (huge.status_code, huge.json()) == (400, not_a_member(2**70))
    assert contact_of(erp_login) == owner.pk


def test_the_role_is_asked_before_the_email_is_looked_up(erp_login, dan):
    """A member who may not set it learns nothing about who is a member."""
    response = put(dan, erp_login, {"email": "nobody@example.com"})

    assert (response.status_code, response.json()) == (403, REFUSED)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (
            {"contact_id": None, "email": "dan@example.com"},
            {"non_field_errors": ["Send contact_id or email, not both."]},
        ),
        ({}, {"non_field_errors": ["Send contact_id or email."]}),
        ({"email": None}, {"email": ["This field may not be null."]}),
        ({"email": "not an email"}, {"email": ["Enter a valid email address."]}),
        (
            {"email": f"{'a' * 250}@example.com"},
            {"email": ["Ensure this field has no more than 254 characters."]},
        ),
        ({"contact_id": "dan"}, {"contact_id": ["A valid integer is required."]}),
    ],
)
def test_a_body_that_names_nobody_right_is_a_400_before_the_role(
    erp_login, carol, body, error
):
    response = put(carol, erp_login, body)

    assert (response.status_code, response.json()) == (400, error)


def test_an_unknown_monitor_is_a_404_before_the_body(carol):
    response = put(carol, Monitor(pk=999_999), {})

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Monitor 999999 not found."},
    )


def test_null_clears_it(erp_login, erin):
    response = put(erin, erp_login, {"contact_id": None})

    assert (response.status_code, response.json()["contact"]) == (200, None)
    assert contact_of(erp_login) is None


def test_the_same_contact_again_writes_and_logs_nothing(erp_login, erin, owner, caplog):
    caplog.set_level(logging.INFO, logger="monitors.services")
    with CaptureQueriesContext(connection) as queries:
        response = put(erin, erp_login, {"email": owner.user.email})

    assert response.status_code == 200
    assert not [q for q in queries.captured_queries if q["sql"].startswith("UPDATE")]
    assert not [r for r in caplog.records if r.name == "monitors.services"]


def test_the_answer_is_the_monitor_as_a_read_shows_it(erp_login, erin, dan):
    changed = put(erin, erp_login, {"email": "dan@example.com"}).json()

    assert changed == as_(erin).get(f"/monitors/{erp_login.pk}/").json()


def test_the_role_is_the_one_of_the_team_the_monitor_is_in_now(
    erp_login, erin, dan, payroll, admin
):
    as_(admin).put(
        f"/monitors/{erp_login.pk}/team/", {"team_id": payroll.pk}, format="json"
    )

    assert put(erin, erp_login, {"email": "dan@example.com"}).status_code == 403


def test_a_change_of_contact_keeps_every_check_hour_incident_and_alert_and_the_team(
    erp_login, erp, erin, dan
):
    hour = (timezone.now() - timedelta(days=2)).replace(minute=0, second=0)
    for minute in range(3):
        Check.objects.create(
            monitor=erp_login,
            checked_at=hour.replace(minute=minute),
            outcome="down",
            latency_ms=100,
            error_type="timeout",
        )
    CheckHour.objects.create(
        monitor=erp_login, hour=hour, checks=60, failures=3, latency_buckets={"48": 60}
    )
    incident_rules.resolve_incident(
        incident_rules.open_incident_for(erp_login, cause="earlier")
    )
    still_open = incident_rules.open_incident_for(erp_login, cause="now")

    def counts() -> dict[str, int]:
        return {
            "checks": Check.objects.filter(monitor=erp_login).count(),
            "hours": CheckHour.objects.filter(monitor=erp_login).count(),
            "incidents": Incident.objects.filter(monitor=erp_login).count(),
            "alerts": Alert.objects.filter(incident__monitor=erp_login).count(),
        }

    before = counts()
    assert before == {"checks": 3, "hours": 1, "incidents": 2, "alerts": 3}

    assert put(erin, erp_login, {"email": "dan@example.com"}).status_code == 200
    assert counts() == before
    assert delete(erin, erp_login).status_code == 204
    assert counts() == before
    assert Monitor.objects.get(pk=erp_login.pk).team == erp
    assert Incident.objects.get(pk=still_open.pk).resolved_at is None


def test_a_monitor_without_a_contact_is_still_checked(erp_login, erin):
    put(erin, erp_login, {"contact_id": None})

    assert services.claim_due_monitors() == [(erp_login.pk, erp_login.interval_s)]


# --- stepping down and clearing ---------------------------------------------------


def test_the_contact_steps_down_and_still_reads_the_monitor(erp_login, carol, admin):
    put(admin, erp_login, {"contact_id": carol.pk})

    assert delete(carol, erp_login).status_code == 204
    assert contact_of(erp_login) is None
    assert as_(carol).get(f"/monitors/{erp_login.pk}/").status_code == 200
    again = delete(carol, erp_login)
    assert (again.status_code, again.json()) == (403, REFUSED)


def test_a_member_may_not_clear_a_colleagues_contact(erp_login, dan, owner):
    response = delete(dan, erp_login)

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert contact_of(erp_login) == owner.pk


def test_the_teams_lead_clears_it(erp_login, erin):
    assert delete(erin, erp_login).status_code == 204
    assert contact_of(erp_login) is None


def test_clearing_a_monitor_without_a_contact_writes_nothing(admin):
    monitor = create_monitor(None, name="orphan")

    with CaptureQueriesContext(connection) as queries:
        response = delete(admin, monitor)

    assert response.status_code == 204
    assert not [q for q in queries.captured_queries if q["sql"].startswith("UPDATE")]


# --- naming it on creation ---------------------------------------------------------


def create(caller: Membership, team: Team | None, **fields) -> Any:
    body = {**MONITOR_PAYLOAD, "team_id": team and team.pk, **fields}
    return as_(caller).post("/monitors/", body, format="json")


def created_contact(response) -> int | None:
    assert response.status_code == 201, response.json()
    contact = response.json()["contact"]
    return None if contact is None else contact["id"]


@pytest.mark.parametrize("team", ["erp", None])
def test_an_admin_names_anyone_or_nobody(request, admin, carol, team):
    in_team = team and request.getfixturevalue(team)

    assert created_contact(create(admin, in_team, contact_id=carol.pk)) == carol.pk
    assert created_contact(create(admin, in_team, name="b", contact_id=None)) is None


def test_a_lead_who_is_a_member_names_themselves_or_nobody(erp, erin, carol):
    assert created_contact(create(erin, erp, contact_id=erin.pk)) == erin.pk
    assert created_contact(create(erin, erp, name="b", contact_id=None)) is None
    for other in (carol.pk, 999_999):
        response = create(erin, erp, name="c", contact_id=other)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert Monitor.objects.count() == 2


def test_a_lead_who_is_an_admin_names_anyone_on_creation(erp, erin, carol):
    Membership.objects.filter(pk=erin.pk).update(role=Membership.Role.ADMIN)

    assert created_contact(create(erin, erp, contact_id=carol.pk)) == carol.pk


def test_a_team_member_names_only_themselves(erp, dan, carol):
    assert created_contact(create(dan, erp, contact_id=dan.pk)) == dan.pk
    assert created_contact(create(dan, erp, name="b")) == dan.pk
    for other in (carol.pk, None, 999_999):
        response = create(dan, erp, name="c", contact_id=other)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert Monitor.objects.count() == 2


def test_a_lead_naming_someone_on_a_monitor_in_no_team_is_refused(erp, erin, carol):
    response = create(erin, None, contact_id=carol.pk)

    assert (response.status_code, response.json()) == (403, REFUSED)


def test_an_admin_naming_another_organizations_member_is_a_400(admin, globex):
    with globex:
        gina = membership_of(User.objects.create_user("gina@example.com"), globex)

    response = create(admin, None, contact_id=gina.pk)

    assert (response.status_code, response.json()) == (400, not_a_member(gina.pk))
    assert not Monitor.objects.exists()


def test_a_change_that_sends_contact_id_changes_nothing(erp_login, admin, carol, owner):
    response = as_(admin).patch(
        f"/monitors/{erp_login.pk}/", {"contact_id": carol.pk}, format="json"
    )

    assert response.status_code == 200
    assert contact_of(erp_login) == owner.pk


# --- ?contact=none ----------------------------------------------------------------


@pytest.fixture
def some_without(erp, website, erin) -> list[str]:
    """website and erp-login have a contact; erp-free and site-free have none."""
    create_monitor(name="erp-login", team=erp)
    create_monitor(None, name="erp-free", team=erp)
    create_monitor(None, name="site-free")
    return ["erp-free", "site-free"]


@pytest.mark.parametrize("who", ["owner", "admin", "erin", "dan", "carol"])
@pytest.mark.parametrize("query", ["", "&after=0"], ids=["offset", "keyset"])
def test_every_member_lists_the_monitors_without_a_contact(
    request, some_without, who, query
):
    rows = as_(request.getfixturevalue(who)).get(f"/monitors/?contact=none{query}")

    assert [row["name"] for row in rows.json()["results"]] == some_without


def test_the_filter_combines_with_the_others(some_without, carol, erp):
    names = lambda q: [r["name"] for r in as_(carol).get(q).json()["results"]]  # noqa: E731

    assert names(f"/monitors/?contact=none&team={erp.pk}") == ["erp-free"]
    assert names("/monitors/?contact=none&team=none") == ["site-free"]
    assert names("/monitors/?contact=none&in_maintenance=true") == []


@pytest.mark.parametrize("value", ["me", "", "None", "1"])
def test_any_other_value_is_a_400(carol, value):
    response = as_(carol).get(f"/monitors/?contact={value}")

    assert (response.status_code, response.json()) == (
        400,
        {"contact": [f'"{value}" is not a valid choice.']},
    )


def test_the_filter_costs_no_query_more(some_without, carol, django_assert_num_queries):
    client = as_(carol)
    with django_assert_num_queries(4):
        client.get("/monitors/?limit=100")
    with django_assert_num_queries(4):
        client.get("/monitors/?limit=100&contact=none")


# --- the log ----------------------------------------------------------------------


def test_each_change_logs_one_line_with_who_what_and_where(
    erp_login, erin, dan, carol, owner, caplog
):
    caplog.set_level(logging.INFO, logger="monitors.services")
    caplog.handler.addFilter(ContextFilter())
    put(erin, erp_login, {"email": "dan@example.com"})
    delete(dan, erp_login)
    put(erin, erp_login, {"email": "carol@example.com"})
    put(erin, erp_login, {"contact_id": None})

    lines = [
        (
            r.action,
            r.actor_membership_id,
            r.api_key_id,
            r.monitor_id,
            r.previous_contact_id,
            r.contact_id,
            r.organization,
        )
        for r in caplog.records
        if r.name == "monitors.services"
    ]
    where = (erp_login.pk,)
    assert lines == [
        ("monitor_contact_set", erin.pk, None, *where, owner.pk, dan.pk, "acme"),
        ("monitor_contact_released", dan.pk, None, *where, dan.pk, None, "acme"),
        ("monitor_contact_set", erin.pk, None, *where, None, carol.pk, "acme"),
        ("monitor_contact_cleared", erin.pk, None, *where, carol.pk, None, "acme"),
    ]
