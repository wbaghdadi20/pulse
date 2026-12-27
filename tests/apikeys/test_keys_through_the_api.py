"""The ticket's examples: what each kind of key does through the API, and what the
organization looks like to it."""

import pytest

from accounts.models import User
from monitors.models import Monitor
from monitors.serializers import MonitorSerializer
from orgs.models import Membership
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db

KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}


@pytest.fixture
def erp(acme) -> Team:
    return create_team("ERP")


@pytest.fixture
def payroll(acme) -> Team:
    return create_team("Payroll")


def key(role: str, team: Team | None = None):
    _, secret = create_api_key(role, team=team)
    return client_with_key(secret)


def test_a_team_member_key_creates_and_changes_its_teams_monitors_only(erp, payroll):
    client = key("member", erp)
    theirs = create_monitor(name="payroll", team=payroll)

    created = client.post("/monitors/", {**MONITOR_PAYLOAD, "team_id": erp.pk})
    changed = client.patch(f"/monitors/{created.json()['id']}/", {"name": "renamed"})

    assert created.status_code == 201
    assert created.json()["contact"] is None
    assert changed.status_code == 200
    assert client.patch(f"/monitors/{theirs.pk}/", {"name": "x"}).json() == (
        ROLE_NOT_ALLOWED
    )
    assert client.delete(f"/monitors/{created.json()['id']}/").status_code == 403
    assert Monitor.objects.filter(team=erp).count() == 1


def test_a_team_lead_key_deletes_its_teams_monitor(erp):
    monitor = create_monitor(team=erp)

    assert key("lead", erp).delete(f"/monitors/{monitor.pk}/").status_code == 204
    assert not Monitor.objects.filter(pk=monitor.pk).exists()
    assert Monitor.all_objects.get(pk=monitor.pk).deleted_at is not None


def test_an_organization_member_key_reads_everything_and_changes_nothing(erp):
    monitor = create_monitor(team=erp)
    client = key("member")

    assert client.get("/monitors/").json()["count"] == 1
    assert client.get(f"/teams/{erp.pk}/").status_code == 200
    for response in (
        client.post("/monitors/", MONITOR_PAYLOAD),
        client.patch(f"/monitors/{monitor.pk}/", {"name": "x"}),
        client.delete(f"/monitors/{monitor.pk}/"),
        client.post("/teams/", {"name": "new"}),
    ):
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_an_organization_admin_key_never_acts_on_people_or_keys(acme, erp):
    colleague = membership_of(User.objects.create_user("carol@example.com"))
    client = key("admin")

    for response in (
        client.get("/invites/"),
        client.post("/invites/", {"email": "new@example.com", "role": "member"}),
        client.get("/members/"),
        client.patch(f"/members/{colleague.pk}/", {"role": "admin"}),
        client.post(
            f"/teams/{erp.pk}/members/",
            {"email": "carol@example.com", "role": "member"},
        ),
        client.get("/api-keys/"),
        client.post(
            "/api-keys/",
            {"name": "x", "team_id": None, "role": "member", "expires_in_days": 1},
        ),
    ):
        assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)
    assert client.post("/teams/", {"name": "new"}).status_code == 201


def test_the_organization_as_an_organization_key_sees_it(acme):
    body = key("member").get("/").json()

    assert (body["slug"], body["role"], body["teams"]) == ("acme", "member", [])


def test_the_organization_as_a_team_key_sees_it(erp):
    body = key("lead", erp).get("/").json()

    assert (body["role"], body["teams"]) == (
        None,
        [{"id": erp.pk, "name": "ERP", "role": "lead"}],
    )


def test_a_persons_view_of_the_organization_does_not_change(api, membership, erp):
    create_team("Payroll", {membership: TeamRole.MEMBER})
    create_api_key("lead", team=erp)

    body = api.get("/").json()

    assert body["role"] == Membership.Role.OWNER
    assert [team["name"] for team in body["teams"]] == ["Payroll"]


def test_no_key_transfers_ownership_or_names_a_contact_by_id(acme):
    colleague = membership_of(
        User.objects.create_user("admin@example.com"), role=Membership.Role.ADMIN
    )
    client = key("admin")

    for response in (
        client.post("/ownership/", {"membership_id": colleague.pk}),
        client.post("/monitors/", {**MONITOR_PAYLOAD, "contact_id": colleague.pk}),
    ):
        assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)
    assert not Monitor.objects.exists()


def test_a_team_lead_key_names_its_monitors_contact_by_email(erp):
    teammate = membership_of(User.objects.create_user("dev@example.com"))
    monitor = create_monitor(team=erp)
    client = key("lead", erp)

    by_email = client.put(
        f"/monitors/{monitor.pk}/contact/", {"email": "dev@example.com"}
    )
    by_id = client.put(f"/monitors/{monitor.pk}/contact/", {"contact_id": teammate.pk})

    assert by_email.status_code == 200
    assert by_email.json()["contact"] == {"id": teammate.pk, "email": None}
    assert (by_id.status_code, by_id.json()) == (403, KEY_NOT_ALLOWED)


@pytest.fixture
def staffed(acme):
    """ERP with a lead and a member, and a monitor of ERP that its lead answers for."""
    lead = membership_of(User.objects.create_user("lead@example.com"))
    dev = membership_of(User.objects.create_user("dev@example.com"))
    team = create_team("ERP", {lead: TeamRole.LEAD, dev: TeamRole.MEMBER})
    monitor = create_monitor(contact=lead, team=team)
    return team, monitor, lead, dev


def people_seen(client, team: Team, monitor: Monitor) -> dict[str, object]:
    teams = client.get("/teams/").json()["results"]
    detail = client.get(f"/teams/{team.pk}/").json()
    monitors = client.get("/monitors/").json()["results"]
    return {
        "team list leads": teams[0]["leads"],
        "team leads": detail["leads"],
        "team roster": sorted((r["id"], r["email"]) for r in detail["roster"]),
        "monitor list contact": monitors[0]["contact"],
        "monitor contact": client.get(f"/monitors/{monitor.pk}/").json()["contact"],
    }


@pytest.mark.parametrize(
    ("role", "in_team"),
    [("member", False), ("admin", False), ("member", True), ("lead", True)],
    ids=["organization member", "organization admin", "team member", "team lead"],
)
def test_a_key_sees_people_by_membership_id_never_by_email(staffed, role, in_team):
    team, monitor, lead, dev = staffed
    client = key(role, team if in_team else None)

    assert people_seen(client, team, monitor) == {
        "team list leads": [{"id": lead.pk, "email": None}],
        "team leads": [{"id": lead.pk, "email": None}],
        "team roster": [(lead.pk, None), (dev.pk, None)],
        "monitor list contact": {"id": lead.pk, "email": None},
        "monitor contact": {"id": lead.pk, "email": None},
    }


def test_a_person_still_sees_people_by_email(staffed, api, membership):
    team, monitor, lead, dev = staffed

    assert people_seen(api, team, monitor) == {
        "team list leads": [{"id": lead.pk, "email": "lead@example.com"}],
        "team leads": [{"id": lead.pk, "email": "lead@example.com"}],
        "team roster": [(lead.pk, "lead@example.com"), (dev.pk, "dev@example.com")],
        "monitor list contact": {"id": lead.pk, "email": "lead@example.com"},
        "monitor contact": {"id": lead.pk, "email": "lead@example.com"},
    }


def test_a_key_that_changes_a_monitor_or_a_team_gets_no_email_back(staffed):
    team, monitor, lead, _ = staffed
    client = key("admin")

    patched = client.patch(f"/monitors/{monitor.pk}/", {"name": "renamed"})
    renamed = client.patch(f"/teams/{team.pk}/", {"name": "ERP 2"})

    assert patched.json()["contact"] == {"id": lead.pk, "email": None}
    assert renamed.json()["leads"] == [{"id": lead.pk, "email": None}]
    assert {entry["email"] for entry in renamed.json()["roster"]} == {None}


def test_people_are_shown_without_email_when_no_request_is_given(staffed):
    _, monitor, lead, _ = staffed

    shown = MonitorSerializer(monitor, context={"unrouted": set()}).data

    assert shown["contact"] == {"id": lead.pk, "email": None}


def test_a_key_gets_a_teams_people_in_membership_id_order_a_person_in_email_order(
    acme, api, membership
):
    first = membership_of(User.objects.create_user("zed@example.com"))
    second = membership_of(User.objects.create_user("amy@example.com"))
    team = create_team("ERP", {first: TeamRole.LEAD, second: TeamRole.LEAD})

    def order(client) -> dict[str, list[int]]:
        detail = client.get(f"/teams/{team.pk}/").json()
        (listed,) = client.get("/teams/").json()["results"]
        return {
            "list leads": [one["id"] for one in listed["leads"]],
            "leads": [one["id"] for one in detail["leads"]],
            "roster": [one["id"] for one in detail["roster"]],
        }

    assert first.pk < second.pk
    assert order(key("member")) == dict.fromkeys(
        ["list leads", "leads", "roster"], [first.pk, second.pk]
    )
    assert order(api) == dict.fromkeys(
        ["list leads", "leads", "roster"], [second.pk, first.pk]
    )
