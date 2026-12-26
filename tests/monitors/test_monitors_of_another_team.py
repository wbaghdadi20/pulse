"""Every member of an organization reads every monitor of it; a change is allowed by
the caller's role in the monitor's team, and refused with a 403 everywhere else
(docs/adr/0035, 0036). Each route per role: tests/orgs/test_route_actions.py.
Members of other organizations, and people in none: the tenancy test,
tests/orgs/test_every_route.py."""

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from monitors import urls
from monitors.models import Check, Incident, Monitor, Tag
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}

# Every way to reach one monitor by its id: (method, route name, body).
BY_ID = [
    ("get", "monitor-detail", None),
    ("patch", "monitor-detail", {"name": "taken-over"}),
    ("delete", "monitor-detail", None),
    ("put", "monitor-team", {"team_id": None}),
    ("put", "monitor-contact", {"contact_id": None}),
    ("delete", "monitor-contact", None),
    ("put", "monitor-tag", None),
    ("delete", "monitor-tag", None),
    ("post", "monitor-check", None),
    ("get", "monitor-uptime", None),
    ("get", "monitor-breakdown", None),
    ("get", "monitor-alerts", None),
    ("get", "monitor-routing", None),
    ("post", "monitor-incidents", {"cause": "planted"}),
]
# Routes for a deleted monitor, 404 on a live one: tests/monitors/test_restore.py.
ON_DELETED = {"monitor-restore"}
READS = [(m, r, b) for m, r, b in BY_ID if m == "get"]
CHANGES = [(m, r, b) for m, r, b in BY_ID if m != "get"]
# Beyond a member of the monitor's team: deleting it, setting its contact and tagging it
# are its lead's, moving it an admin's. No caller below is a monitor's contact.
NOT_A_TEAM_MEMBERS = {
    ("delete", "monitor-detail"),
    ("put", "monitor-team"),
    ("put", "monitor-contact"),
    ("delete", "monitor-contact"),
    ("put", "monitor-tag"),
    ("delete", "monitor-tag"),
}


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def as_(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)


@pytest.fixture
def owner(membership: Membership) -> Membership:
    """The default account, acme's owner, contact of every monitor below."""
    return membership


@pytest.fixture
def dan(owner) -> Membership:
    """A member of ERP."""
    return person("dan@example.com")


@pytest.fixture
def carol(owner) -> Membership:
    """A member of acme in no team."""
    return person("carol@example.com")


@pytest.fixture
def erp(dan):
    return create_team("ERP", {dan: TeamRole.MEMBER})


@pytest.fixture
def payroll(owner):
    return create_team("Payroll", {person("payroll-lead@example.com"): TeamRole.LEAD})


@pytest.fixture
def payrolls(payroll) -> Monitor:
    return create_monitor(name="payroll-login", team=payroll)


def call(client: APIClient, method: str, route: str, body, pk: int):
    args = [pk]
    if route == "monitor-tag":
        args.append(Tag.objects.get_or_create(name="payments")[0].pk)
    return getattr(client, method)(reverse(route, args=args), body, format="json")


@pytest.mark.parametrize("method, route, body", READS)
def test_a_member_in_no_team_reads_every_monitor(carol, payrolls, method, route, body):
    assert call(as_(carol), method, route, body, payrolls.pk).status_code == 200


@pytest.mark.parametrize("query", ["", "?after=0"], ids=["offset", "keyset"])
def test_the_list_holds_every_monitor_of_the_organization(
    carol, dan, erp, payrolls, query
):
    create_monitor(name="erp-login", team=erp)
    create_monitor(name="website")

    for caller in (carol, dan):
        rows = as_(caller).get(f"/monitors/{query}").json()
        assert [row["name"] for row in rows["results"]] == [
            "payroll-login",
            "erp-login",
            "website",
        ]
        assert rows.get("count", 3) == 3


@pytest.mark.parametrize("count", [1, 20])
def test_reading_costs_the_same_queries_whatever_the_role_or_the_number(
    owner, carol, dan, erp, count, django_assert_num_queries
):
    """SET search_path, the caller's membership, the count, the page, its tags and
    the alert routes: no team role is read for a read."""
    for n in range(count):
        create_monitor(name=f"m{n}", team=erp if n % 2 else None)

    for caller in (owner, carol, dan):
        client = as_(caller)
        with django_assert_num_queries(6):
            client.get("/monitors/?limit=100")


@pytest.mark.parametrize("method, route, body", CHANGES)
def test_a_change_to_another_teams_monitor_is_a_403(
    dan, erp, payrolls, fake_check, method, route, body
):
    response = call(as_(dan), method, route, body, payrolls.pk)

    assert (response.status_code, response.json()) == (403, REFUSED)


@pytest.mark.parametrize("method, route, body", CHANGES)
def test_a_member_in_no_team_changes_nothing(
    carol, erp, fake_check, method, route, body
):
    erps = create_monitor(name="erp-login", team=erp)

    response = call(as_(carol), method, route, body, erps.pk)

    assert (response.status_code, response.json()) == (403, REFUSED)


@pytest.mark.parametrize("method, route, body", CHANGES)
def test_a_monitor_in_no_team_is_the_owners_and_admins_to_change(
    owner, dan, erp, fake_check, method, route, body
):
    website = create_monitor(name="website")
    admin = person("bob@example.com", Membership.Role.ADMIN)
    lead = person("erin@example.com")
    erp.members.create(membership=lead, role=TeamRole.LEAD)

    for refused in (dan, lead):
        response = call(as_(refused), method, route, body, website.pk)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert call(as_(admin), method, route, body, website.pk).status_code < 300


def test_none_of_the_refused_attempts_changed_anything(dan, erp, payrolls, fake_check):
    for method, route, body in CHANGES:
        call(as_(dan), method, route, body, payrolls.pk)

    payrolls.refresh_from_db()  # still there: the DELETE did not delete
    assert payrolls.name == "payroll-login"
    assert fake_check.calls == []
    assert not Check.objects.exists()
    assert not Incident.objects.exists()


def test_the_monitors_own_team_changes_it(dan, erp, fake_check):
    erps = create_monitor(name="erp-login", team=erp)

    for method, route, body in CHANGES:
        if (method, route) not in NOT_A_TEAM_MEMBERS:
            assert call(as_(dan), method, route, body, erps.pk).status_code < 300


@pytest.mark.parametrize("method, route, body", BY_ID)
def test_an_id_never_used_is_still_a_404(carol, method, route, body):
    response = call(as_(carol), method, route, body, 999_999)

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Monitor 999999 not found."},
    )


def test_an_invalid_body_is_a_400_before_the_roles_403(carol, payrolls):
    """What was wrong with the request, then whether the role allows it."""
    patched = as_(carol).patch(
        f"/monitors/{payrolls.pk}/", {"interval_s": 0}, format="json"
    )
    created = as_(carol).post(
        "/monitors/", {**MONITOR_PAYLOAD, "interval_s": 0}, format="json"
    )

    assert patched.status_code == created.status_code == 400
    assert as_(carol).post("/monitors/", MONITOR_PAYLOAD).status_code == 403


def test_every_route_that_takes_a_monitor_id_is_in_the_list_above():
    """A new /monitors/<pk>/... route fails here until it is added to BY_ID."""
    taking_an_id = {
        entry.name
        for entry in urls.urlpatterns
        if str(entry.pattern).startswith("monitors/<int:pk>/")
    }

    assert taking_an_id == {route for _, route, _ in BY_ID} | ON_DELETED


def test_a_name_a_colleague_uses_is_taken(dan, erp):
    create_monitor(name="taken", team=erp)
    other = as_(dan).post(
        "/monitors/",
        {**MONITOR_PAYLOAD, "name": "taken", "team_id": erp.pk},
        format="json",
    )

    assert (other.status_code, other.json()) == (
        409,
        {"detail": 'A monitor named "taken" already exists.'},
    )
    assert Monitor.objects.filter(name="taken").count() == 1
