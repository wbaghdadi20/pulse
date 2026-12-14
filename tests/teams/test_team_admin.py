"""POST /teams/, PATCH and DELETE /teams/<id>/: the owner and admins create and
delete teams, a team's lead renames it too. Each role against every route:
tests/orgs/test_route_actions.py; a team deleted while a monitor is written into
it: tests/teams/test_team_delete_race.py."""

import logging
from datetime import timedelta

import pytest
from django.db.models.functions import Now
from django.utils import timezone

from accounts.models import User
from apikeys.models import ApiKey
from audit.models import AuditEvent
from monitors.models import Monitor
from orgs import services as orgs
from orgs.errors import RoleNotAllowed
from orgs.models import Membership
from orgs.policy import Actor
from teams import services
from teams.errors import TeamNameTaken
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    client_for,
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    membership_of,
    team_member_problems,
)

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def client_of(membership: Membership):
    assert membership.user
    return client_for(membership.user)


@pytest.fixture
def admin(acme):
    return client_of(person("admin@example.com", Membership.Role.ADMIN))


@pytest.fixture
def reader(acme):
    """A member of acme in no team."""
    return client_of(person("reader@example.com"))


# --- creating -----------------------------------------------------------------------


def test_an_admin_creates_a_team_that_every_member_then_reads(admin, reader):
    response = admin.post("/teams/", {"name": "ERP"}, format="json")

    assert response.status_code == 201
    team = Team.objects.get()
    assert response.json() == {
        "id": team.pk,
        "name": "ERP",
        "degraded_latency_ms": None,
        "members": 0,
        "leads": [],
        "created_at": team.created_at.isoformat().replace("+00:00", "Z"),
        "roster": [],
    }
    assert [row["name"] for row in reader.get("/teams/").json()["results"]] == ["ERP"]


@pytest.mark.parametrize("sent", ["  ERP  ", "\tERP\n", " ERP "])
def test_a_name_loses_the_spaces_around_it(api, sent):
    assert api.post("/teams/", {"name": sent}, format="json").json()["name"] == "ERP"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({}, "This field is required."),
        ({"name": ""}, "This field may not be blank."),
        ({"name": "   "}, "This field may not be blank."),
        ({"name": None}, "This field may not be null."),
        ({"name": "x" * 101}, "Ensure this field has no more than 100 characters."),
    ],
)
def test_a_name_that_is_missing_blank_or_too_long_is_a_400(api, body, error):
    response = api.post("/teams/", body, format="json")

    assert (response.status_code, response.json()) == (400, {"name": [error]})
    assert not Team.objects.exists()


def test_a_name_of_100_characters_once_trimmed_is_kept(api):
    response = api.post("/teams/", {"name": f" {'x' * 100} "}, format="json")

    assert response.json()["name"] == "x" * 100


@pytest.mark.parametrize("sent", ["ERP", "erp", " Erp "])
def test_a_name_taken_ignoring_case_is_a_409(api, sent):
    create_team("ERP")

    response = api.post("/teams/", {"name": sent}, format="json")

    assert (response.status_code, response.json()) == (
        409,
        {"detail": f'A team named "{sent.strip()}" exists.'},
    )
    assert Team.objects.count() == 1


def test_a_name_is_taken_the_same_way_in_a_new_organization(acme):
    """uq_team_name is a unique index, which the clone keeps under its name."""
    org = orgs.create_organization("Later", "later", by="test")
    owner = membership_of(User.objects.create_user("later@example.com"), org)

    with org:
        services.create_team(Actor.of(owner), "ERP")
        with pytest.raises(TeamNameTaken):
            services.create_team(Actor.of(owner), "erp")


@pytest.mark.parametrize("role", [TeamRole.LEAD, TeamRole.MEMBER])
def test_only_the_owner_and_admins_create_teams(acme, role):
    erin = person("erin@example.com")
    create_team("ERP", {erin: role})

    response = client_of(erin).post("/teams/", {"name": "Mine"}, format="json")

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert Team.objects.count() == 1


def test_an_invalid_name_is_a_400_before_the_role(reader):
    assert reader.post("/teams/", {"name": ""}, format="json").status_code == 400


def test_creating_a_team_takes_thirteen_queries(admin, django_assert_num_queries):
    """SET search_path into the organization, the token's user with their
    membership, a savepoint for the transaction and one around the INSERT, the
    audit entry (the creator's team roles, their account, its INSERT), the
    releases, then the team as GET /teams/<id>/ reads it: the team, its leads, its
    roster."""
    with django_assert_num_queries(13):
        assert admin.post("/teams/", {"name": "new"}, format="json").status_code == 201


# --- renaming -----------------------------------------------------------------------


@pytest.fixture
def erp(acme) -> Team:
    """ERP, led by erin, with dan in it."""
    return create_team(
        "ERP",
        {
            person("erin@example.com"): TeamRole.LEAD,
            person("dan@example.com"): TeamRole.MEMBER,
        },
    )


def as_(email: str):
    return client_for(User.objects.get(email=email))


def test_the_lead_renames_the_team_and_its_people_and_monitors_stay(erp):
    monitor = create_monitor(name="erp-login", team=erp)

    response = as_("erin@example.com").patch(
        f"/teams/{erp.pk}/", {"name": " ERP systems "}, format="json"
    )

    assert response.status_code == 200
    shown = response.json()
    assert (shown["id"], shown["name"], shown["members"]) == (erp.pk, "ERP systems", 2)
    assert [entry["email"] for entry in shown["roster"]] == [
        "dan@example.com",
        "erin@example.com",
    ]
    assert Monitor.objects.get(pk=monitor.pk).team == erp
    assert team_member_problems() == []


@pytest.mark.parametrize("client", ["admin", "api"])
def test_the_owner_and_admins_rename_any_team(erp, request, client):
    renamer = request.getfixturevalue(client)

    response = renamer.patch(f"/teams/{erp.pk}/", {"name": "Billing"}, format="json")

    assert response.status_code == 200
    assert Team.objects.get(pk=erp.pk).name == "Billing"


def test_a_member_of_the_team_and_a_lead_of_another_may_not_rename_it(erp):
    payroll_lead = person("paula@example.com")
    create_team("Payroll", {payroll_lead: TeamRole.LEAD})

    for client in (as_("dan@example.com"), client_of(payroll_lead)):
        response = client.patch(f"/teams/{erp.pk}/", {"name": "x"}, format="json")
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert Team.objects.get(pk=erp.pk).name == "ERP"


def test_another_teams_name_is_a_409_and_its_own_in_another_case_is_kept(erp):
    create_team("Payroll")
    lead = as_("erin@example.com")

    taken = lead.patch(f"/teams/{erp.pk}/", {"name": "payroll"}, format="json")
    recased = lead.patch(f"/teams/{erp.pk}/", {"name": "Erp"}, format="json")

    assert (taken.status_code, taken.json()) == (
        409,
        {"detail": 'A team named "payroll" exists.'},
    )
    assert (recased.status_code, recased.json()["name"]) == (200, "Erp")


def test_an_empty_change_changes_nothing_and_still_needs_the_role(erp, reader):
    assert as_("erin@example.com").patch(f"/teams/{erp.pk}/", {}).status_code == 200
    assert reader.patch(f"/teams/{erp.pk}/", {}).status_code == 403
    assert Team.objects.get(pk=erp.pk).name == "ERP"


def test_what_is_not_there_and_an_invalid_name_come_before_the_role(erp, reader):
    missing = reader.patch("/teams/999999/", {"name": "x"}, format="json")
    invalid = reader.patch(f"/teams/{erp.pk}/", {"name": ""}, format="json")

    assert (missing.status_code, missing.json()) == (
        404,
        {"detail": "Team 999999 not found."},
    )
    assert invalid.status_code == 400


def test_a_team_deleted_after_it_was_read_is_a_404(erp, membership, monkeypatch):
    gone = Team(pk=999_999, name="gone")
    monkeypatch.setattr(services, "team_by_id", lambda pk: gone)

    response = client_of(membership).patch(
        f"/teams/{gone.pk}/", {"name": "x"}, format="json"
    )

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Team 999999 not found."},
    )


# --- deleting -----------------------------------------------------------------------


def test_an_admin_deletes_a_team_and_everyones_place_in_it(erp, admin):
    people = set(TeamMember.objects.values_list("membership_id", flat=True))

    response = admin.delete(f"/teams/{erp.pk}/")

    assert (response.status_code, response.content) == (204, b"")
    assert not Team.objects.exists()
    assert not TeamMember.objects.exists()
    assert Membership.objects.active().filter(pk__in=people).count() == 2


@pytest.mark.parametrize(
    ("count", "noun", "them"), [(1, "monitor", "it"), (4, "monitors", "them")]
)
def test_a_team_with_monitors_is_a_409_saying_how_many(erp, admin, count, noun, them):
    for n in range(count):
        create_monitor(name=f"erp-{n}", team=erp)
    create_monitor(name="website")

    response = admin.delete(f"/teams/{erp.pk}/")

    assert (response.status_code, response.json()) == (
        409,
        {
            "detail": f"This team has {count} {noun}. Move {them} to another team "
            "or to organization level first."
        },
    )
    assert Team.objects.filter(pk=erp.pk).exists()
    assert TeamMember.objects.count() == 2
    assert Monitor.objects.filter(team=erp).count() == count


def test_once_its_monitors_are_moved_out_it_is_deleted(erp, admin):
    monitor = create_monitor(name="erp-login", team=erp)
    assert admin.delete(f"/teams/{erp.pk}/").status_code == 409

    Monitor.objects.filter(pk=monitor.pk).update(team=None)

    assert admin.delete(f"/teams/{erp.pk}/").status_code == 204
    assert Monitor.objects.get(pk=monitor.pk).team is None


def deleted_in(team, name: str) -> Monitor:
    monitor = create_monitor(name=name, team=team)
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7)
    )
    return monitor


def test_a_team_whose_monitors_are_all_deleted_is_deleted_and_they_move_out(erp, admin):
    first, second = deleted_in(erp, "erp-login"), deleted_in(erp, "erp-api")

    response = admin.delete(f"/teams/{erp.pk}/")

    assert response.status_code == 204
    assert not Team.objects.filter(pk=erp.pk).exists()
    kept = Monitor.all_objects.filter(pk__in=[first.pk, second.pk])
    assert [(m.team_id, m.deleted_at is not None) for m in kept] == [(None, True)] * 2
    moves = AuditEvent.objects.filter(action="monitor.moved").order_by("target_id")
    assert [(e.target_id, e.changes) for e in moves] == [
        (m.pk, {"team_id": {"before": erp.pk, "after": None}})
        for m in sorted([first, second], key=lambda m: m.pk)
    ]


def test_a_team_with_live_and_deleted_monitors_is_a_409_counting_the_live(erp, admin):
    deleted = deleted_in(erp, "erp-old")
    create_monitor(name="erp-login", team=erp)

    response = admin.delete(f"/teams/{erp.pk}/")

    assert (response.status_code, response.json()["detail"]) == (
        409,
        "This team has 1 monitor. Move it to another team or to organization "
        "level first.",
    )
    assert Monitor.all_objects.get(pk=deleted.pk).team_id == erp.pk
    assert not AuditEvent.objects.filter(action="monitor.moved").exists()


def test_only_the_owner_and_admins_delete_teams(erp, reader):
    for client in (as_("erin@example.com"), as_("dan@example.com"), reader):
        response = client.delete(f"/teams/{erp.pk}/")
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert Team.objects.filter(pk=erp.pk).exists()


def test_a_team_that_is_not_there_is_a_404_before_the_role(reader, admin):
    for client in (reader, admin):
        response = client.delete("/teams/999999/")
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "Team 999999 not found."},
        )


def test_an_admin_demoted_since_the_request_began_may_not_delete(erp, acme):
    """The role is read again under the organization's lock: `bob` is the
    membership the request read, still an admin."""
    bob = person("bob@example.com", Membership.Role.ADMIN)
    Membership.objects.filter(pk=bob.pk).update(role=Membership.Role.MEMBER)

    with pytest.raises(RoleNotAllowed):
        services.delete_team(Actor.of(bob), erp.pk)
    assert Team.objects.filter(pk=erp.pk).exists()


def test_a_deletion_is_logged_with_who_did_it(erp, admin, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.members"):
        admin.delete(f"/teams/{erp.pk}/")

    (record,) = [r for r in caplog.records if r.getMessage().startswith("team_deleted")]
    assert record.getMessage() == f"team_deleted: team {erp.pk} (ERP)"
    assert record.actor_id == User.objects.get(email="admin@example.com").pk
    assert record.organization == "acme"


# --- with API keys ------------------------------------------------------------------


def ended(**fields):
    return {
        "created_at": Now() - timedelta(days=2),
        "expires_at": Now() - timedelta(days=1),
        **fields,
    }


@pytest.mark.parametrize("count", [1, 2])
def test_a_team_with_keys_in_use_is_not_deleted(erp, admin, count):
    for _ in range(count):
        create_api_key("member", team=erp)
    detail = {
        1: "This team has 1 API key in use. Revoke it first.",
        2: "This team has 2 API keys in use. Revoke them first.",
    }[count]

    response = admin.delete(f"/teams/{erp.pk}/")

    assert (response.status_code, response.json()) == (409, {"detail": detail})
    assert Team.objects.filter(pk=erp.pk).exists()
    assert ApiKey.objects.count() == count


def test_once_its_keys_are_revoked_the_team_goes_with_them(erp, admin):
    stored, _ = create_api_key("member", team=erp)
    admin.delete(f"/api-keys/{stored.pk}/")

    assert admin.delete(f"/teams/{erp.pk}/").status_code == 204
    assert not Team.objects.filter(pk=erp.pk).exists()
    assert not ApiKey.objects.exists()


def test_a_team_with_only_an_expired_key_is_deleted_with_it(erp, admin):
    create_api_key("member", team=erp, **ended())

    assert admin.delete(f"/teams/{erp.pk}/").status_code == 204
    assert not ApiKey.objects.exists()


def test_the_keys_conflict_comes_before_the_monitors(erp, admin):
    create_api_key("lead", team=erp)
    create_monitor(team=erp)

    first = admin.delete(f"/teams/{erp.pk}/")
    ApiKey.objects.update(revoked_at=Now())
    then = admin.delete(f"/teams/{erp.pk}/")

    assert first.json()["detail"].startswith("This team has 1 API key in use.")
    assert then.json()["detail"].startswith("This team has 1 monitor.")


def test_an_admin_key_deletes_a_team_and_the_log_names_the_key(erp, acme, caplog):
    stored, secret = create_api_key("admin")

    with caplog.at_level(logging.INFO, logger="orgs.members"):
        response = client_with_key(secret).delete(f"/teams/{erp.pk}/")

    assert response.status_code == 204
    (record,) = [r for r in caplog.records if r.getMessage().startswith("team_deleted")]
    assert (record.actor_id, record.api_key_id) == (None, stored.pk)


@pytest.mark.parametrize("role", ["member", "lead"])
def test_a_key_that_is_no_admin_may_not_delete_a_team(erp, acme, role):
    _, secret = create_api_key(role, team=erp if role == "lead" else None)

    response = client_with_key(secret).delete(f"/teams/{erp.pk}/")

    assert (response.status_code, response.json()["code"]) == (403, "role_not_allowed")
    assert Team.objects.filter(pk=erp.pk).exists()


# --- queries ------------------------------------------------------------------------


@pytest.mark.parametrize("people", [1, 20])
def test_renaming_takes_the_same_queries_however_many_people(
    django_assert_num_queries, people
):
    """SET search_path, the token's user with their membership, the team, the lead's
    team roles, a savepoint, the team's row locked, the UPDATE in a savepoint, the
    audit entry (the lead's account, its INSERT), the releases, then the team as
    GET /teams/<id>/ reads it."""
    lead = person("erin@example.com")
    others = {person(f"p{n}@example.com"): TeamRole.MEMBER for n in range(people)}
    erp = create_team("ERP", {lead: TeamRole.LEAD, **others})
    client = client_of(lead)

    with django_assert_num_queries(15):
        response = client.patch(f"/teams/{erp.pk}/", {"name": "x"}, format="json")

    assert response.json()["members"] == people + 1


@pytest.mark.parametrize("people", [1, 20])
def test_deleting_takes_the_same_queries_however_many_people(
    admin, django_assert_num_queries, people
):
    """SET search_path, the token's user with their membership, the team, a
    savepoint, SET CONSTRAINTS for monitors and for API keys, the organization's row
    locked, the caller's membership again, the team's row locked, its usable keys
    counted, its ended keys deleted, its deleted monitors locked (none to move), the
    audit entry (the admin's team roles and account, its INSERT), the DELETE in a
    savepoint of its own (Postgres deletes the team's people with it), and the two
    releases."""
    erp = create_team(
        "ERP", {person(f"p{n}@example.com"): TeamRole.MEMBER for n in range(people)}
    )

    with django_assert_num_queries(19):
        assert admin.delete(f"/teams/{erp.pk}/").status_code == 204

    assert not TeamMember.objects.exists()
