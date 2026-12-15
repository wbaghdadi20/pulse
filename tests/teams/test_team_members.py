"""POST /teams/<id>/members/, PATCH and DELETE /teams/<id>/members/<membership id>/:
the owner and admins put anyone in a team in either role and change roles, a lead
adds and removes members, anyone leaves. Each role against every route:
tests/orgs/test_route_actions.py; two connections at once:
tests/teams/test_team_member_races.py."""

import logging
from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from monitors.models import Monitor
from orgs.errors import RoleNotAllowed
from orgs.models import Membership
from orgs.policy import SecondFactor
from teams import services
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    client_for,
    create_monitor,
    create_team,
    membership_of,
    owner_problems,
    team_member_problems,
)

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}
NO_SUCH_MEMBER = {"email": ["No active member of this organization has this email."]}


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def client_of(membership: Membership) -> APIClient:
    assert membership.user
    return client_for(membership.user)


def iso(entry: TeamMember) -> str:
    return entry.created_at.isoformat().replace("+00:00", "Z")


def roster(team: Team) -> dict[str, str]:
    return dict(
        TeamMember.objects.filter(team=team).values_list(
            "membership__user__email", "role"
        )
    )


@pytest.fixture(autouse=True)
def owner(acme) -> Iterator[Membership]:
    """Every test's organization has its one owner; the rules hold after each."""
    yield person("owner@example.com", Membership.Role.OWNER)
    assert team_member_problems() == []
    assert owner_problems() == []


@pytest.fixture
def bob(owner) -> Membership:
    """An admin, in no team."""
    return person("bob@example.com", Membership.Role.ADMIN)


@pytest.fixture
def erin(owner) -> Membership:
    return person("erin@example.com")


@pytest.fixture
def carol(owner) -> Membership:
    return person("carol@example.com")


@pytest.fixture
def dan(owner) -> Membership:
    """In no team."""
    return person("dan@example.com")


@pytest.fixture
def erp(erin, carol) -> Team:
    """ERP, led by erin, with carol in it."""
    return create_team("ERP", {erin: TeamRole.LEAD, carol: TeamRole.MEMBER})


@pytest.fixture
def payroll_lead(owner) -> Membership:
    paula = person("paula@example.com")
    create_team("Payroll", {paula: TeamRole.LEAD})
    return paula


def add(client: APIClient, team: Team | int, email: str, role: str = "member"):
    pk = team.pk if isinstance(team, Team) else team
    return client.post(
        f"/teams/{pk}/members/", {"email": email, "role": role}, format="json"
    )


def set_role(client: APIClient, team: Team, membership: Membership | int, role: str):
    pk = membership.pk if isinstance(membership, Membership) else membership
    return client.patch(
        f"/teams/{team.pk}/members/{pk}/", {"role": role}, format="json"
    )


def remove(client: APIClient, team: Team, membership: Membership | int):
    pk = membership.pk if isinstance(membership, Membership) else membership
    return client.delete(f"/teams/{team.pk}/members/{pk}/")


# --- adding -------------------------------------------------------------------------


def test_an_admin_adds_someone_as_lead_and_the_roster_shows_them(erp, bob, dan):
    response = add(client_of(bob), erp, "dan@example.com", "lead")

    assert response.status_code == 201
    entry = TeamMember.objects.get(team=erp, membership=dan)
    assert response.json() == {
        "id": dan.pk,
        "email": "dan@example.com",
        "role": "lead",
        "added_at": iso(entry),
    }
    team = client_of(dan).get(f"/teams/{erp.pk}/").json()
    assert [lead["email"] for lead in team["leads"]] == [
        "dan@example.com",
        "erin@example.com",
    ]


def test_the_owner_adds_someone_as_member(erp, owner, dan):
    response = add(client_of(owner), erp, "dan@example.com")

    assert (response.status_code, response.json()["role"]) == (201, "member")
    assert roster(erp)["dan@example.com"] == "member"


@pytest.mark.parametrize("sent", ["dan@example.com", " DAN@Example.COM "])
def test_a_lead_adds_a_member_by_email_in_any_case(erp, erin, dan, sent):
    response = add(client_of(erin), erp, sent)

    assert (response.status_code, response.json()["email"]) == (201, "dan@example.com")
    assert roster(erp) == {
        "erin@example.com": "lead",
        "carol@example.com": "member",
        "dan@example.com": "member",
    }


def test_a_lead_may_not_make_a_lead(erp, erin, dan):
    response = add(client_of(erin), erp, "dan@example.com", "lead")

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert "dan@example.com" not in roster(erp)


def test_a_team_member_a_lead_of_another_team_and_a_member_in_no_team_may_not_add(
    erp, carol, payroll_lead, dan
):
    reader = person("reader@example.com")
    for caller in (carol, payroll_lead, reader):
        response = add(client_of(caller), erp, "dan@example.com")
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert "dan@example.com" not in roster(erp)


@pytest.mark.parametrize(
    "email",
    [
        "nobody@example.com",  # no account
        "stranger@example.com",  # an account, in no organization
        "gina@example.com",  # globex's
    ],
)
def test_an_email_that_is_no_active_member_here_is_the_same_400(
    erp, bob, globex, email
):
    User.objects.create_user("stranger@example.com")
    membership_of(User.objects.create_user("gina@example.com"), globex)

    response = add(client_of(bob), erp, email)

    assert (response.status_code, response.json()) == (400, NO_SUCH_MEMBER)
    assert TeamMember.objects.filter(team=erp).count() == 2


@pytest.mark.parametrize("role", ["member", "lead"])
def test_someone_already_in_the_team_is_a_409_in_either_role(erp, bob, role):
    response = add(client_of(bob), erp, "Carol@example.com", role)

    assert (response.status_code, response.json()) == (
        409,
        {"detail": "carol@example.com is already in this team."},
    )
    assert roster(erp)["carol@example.com"] == "member"


def test_the_owner_and_an_admin_may_be_in_a_team_too(erp, owner, bob):
    for email in ("owner@example.com", "bob@example.com"):
        assert add(client_of(bob), erp, email).status_code == 201
    assert roster(erp)["owner@example.com"] == "member"


@pytest.mark.parametrize(
    ("body", "errors"),
    [
        (
            {},
            {"email": ["This field is required."], "role": ["This field is required."]},
        ),
        (
            {"email": "not an email", "role": "member"},
            {"email": ["Enter a valid email address."]},
        ),
        (
            {"email": "dan@example.com", "role": "admin"},
            {"role": ['"admin" is not a valid choice.']},
        ),
        (
            {"email": "dan@example.com", "role": "owner"},
            {"role": ['"owner" is not a valid choice.']},
        ),
        ({"email": "dan@example.com"}, {"role": ["This field is required."]}),
    ],
)
def test_an_invalid_body_is_a_400(erp, bob, dan, body, errors):
    response = client_of(bob).post(f"/teams/{erp.pk}/members/", body, format="json")

    assert (response.status_code, response.json()) == (400, errors)
    assert "dan@example.com" not in roster(erp)


def test_a_team_that_is_not_there_is_a_404_before_the_body(bob):
    response = add(client_of(bob), 999_999, "not an email")

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Team 999999 not found."},
    )


def test_the_body_comes_before_the_role_and_the_role_before_the_email(erp, carol):
    """Whether an email is a member's here is the owner's and admins' to know (the
    member list), and a lead's: a caller who may not add cannot ask it."""
    member = client_of(carol)

    invalid = add(member, erp, "not an email")
    unknown = add(member, erp, "nobody@example.com")

    assert invalid.status_code == 400
    assert (unknown.status_code, unknown.json()) == (403, REFUSED)


def test_an_admin_demoted_since_the_request_began_may_not_add(erp, bob, dan):
    """The role is read again under the organization's lock: `bob` is the
    membership the request read, still an admin."""
    Membership.objects.filter(pk=bob.pk).update(role=Membership.Role.MEMBER)

    with pytest.raises(RoleNotAllowed):
        services.add_team_member(
            bob, erp, "dan@example.com", TeamRole.LEAD, factor=SecondFactor.PROVEN
        )
    assert "dan@example.com" not in roster(erp)


def test_adding_is_logged_with_who_did_it(erp, erin, dan, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.members"):
        add(client_of(erin), erp, "dan@example.com")

    (record,) = [r for r in caplog.records if r.getMessage().startswith("team_member")]
    assert record.getMessage() == (
        f"team_member_added: membership {dan.pk} to team {erp.pk} (ERP) as member"
    )
    assert (record.actor_id, record.team_id, record.membership_id) == (
        erin.user_id,
        erp.pk,
        dan.pk,
    )
    assert record.organization == "acme"


# --- changing a role ----------------------------------------------------------------


def test_an_admin_makes_a_member_lead_and_a_lead_member(erp, bob, erin, carol):
    promoted = set_role(client_of(bob), erp, carol, "lead")
    demoted = set_role(client_of(bob), erp, erin, "member")

    entry = TeamMember.objects.get(team=erp, membership=carol)
    assert (promoted.status_code, promoted.json()) == (
        200,
        {
            "id": carol.pk,
            "email": "carol@example.com",
            "role": "lead",
            "added_at": iso(entry),
        },
    )
    assert (demoted.status_code, demoted.json()["role"]) == (200, "member")
    assert roster(erp) == {"erin@example.com": "member", "carol@example.com": "lead"}


def test_the_same_role_again_changes_nothing_and_logs_nothing(erp, bob, carol, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.members"):
        response = set_role(client_of(bob), erp, carol, "member")

    assert (response.status_code, response.json()["role"]) == (200, "member")
    assert not [r for r in caplog.records if r.getMessage().startswith("team_member")]


def test_only_the_owner_and_admins_change_roles_a_lead_not_even_their_own(
    erp, erin, carol, payroll_lead
):
    reader = person("reader@example.com")
    attempts = [
        (erin, carol, "lead"),
        (erin, erin, "member"),
        (carol, carol, "lead"),
        (payroll_lead, carol, "lead"),
        (reader, carol, "lead"),
    ]
    for caller, target, role in attempts:
        response = set_role(client_of(caller), erp, target, role)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert roster(erp) == {"erin@example.com": "lead", "carol@example.com": "member"}


def test_someone_not_in_this_team_is_a_404(erp, bob, dan, payroll_lead):
    """Dan is in no team, Paula in another one."""
    for target in (dan, payroll_lead, 999_999):
        pk = target.pk if isinstance(target, Membership) else target
        response = set_role(client_of(bob), erp, pk, "lead")
        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Membership {pk} is not in team {erp.pk}."},
        )


@pytest.mark.parametrize(
    ("body", "errors"),
    [
        ({}, {"role": ["This field is required."]}),
        ({"role": "admin"}, {"role": ['"admin" is not a valid choice.']}),
    ],
)
def test_an_invalid_role_is_a_400(erp, bob, carol, body, errors):
    response = client_of(bob).patch(
        f"/teams/{erp.pk}/members/{carol.pk}/", body, format="json"
    )

    assert (response.status_code, response.json()) == (400, errors)


def test_what_is_not_there_and_an_invalid_role_come_before_the_role(erp, carol, dan):
    member = client_of(carol)

    no_team = member.patch(f"/teams/999999/members/{carol.pk}/", {"role": "x"})
    not_in_it = set_role(member, erp, dan, "x")
    invalid = set_role(member, erp, carol, "x")
    refused = set_role(member, erp, carol, "lead")

    assert (no_team.status_code, not_in_it.status_code) == (404, 404)
    assert (invalid.status_code, refused.status_code) == (400, 403)


def test_an_admin_demoted_since_the_request_began_may_not_change_a_role(
    erp, bob, carol
):
    entry = services.team_member(erp, carol.pk)
    Membership.objects.filter(pk=bob.pk).update(role=Membership.Role.MEMBER)

    with pytest.raises(RoleNotAllowed):
        services.change_team_member(
            bob, entry, TeamRole.LEAD, factor=SecondFactor.PROVEN
        )
    assert roster(erp)["carol@example.com"] == "member"


def test_someone_whose_account_is_gone_keeps_no_role_but_can_be_taken_out(erp, bob):
    """A place left by an account deleted from the shell: no role is changed for
    it, and an admin can still clear it."""
    gone = person("gone@example.com")
    TeamMember.objects.create(team=erp, membership=gone, role=TeamRole.MEMBER)
    User.objects.filter(email="gone@example.com").delete()
    admin = client_of(bob)

    response = set_role(admin, erp, gone, "lead")

    assert (response.status_code, response.json()) == (
        404,
        {"detail": f"Membership {gone.pk} is not in team {erp.pk}."},
    )
    assert remove(admin, erp, gone).status_code == 204


def test_a_role_change_is_logged(erp, bob, carol, caplog):
    with caplog.at_level(logging.INFO, logger="orgs.members"):
        set_role(client_of(bob), erp, carol, "lead")

    (record,) = [r for r in caplog.records if r.getMessage().startswith("team_member")]
    assert record.getMessage() == (
        f"team_member_role_changed: membership {carol.pk} in team {erp.pk} (ERP) "
        "to lead"
    )
    assert (record.actor_id, record.team_id, record.membership_id) == (
        bob.user_id,
        erp.pk,
        carol.pk,
    )


# --- removing and leaving -----------------------------------------------------------


@pytest.mark.parametrize("target", ["erin", "carol"])
def test_an_admin_removes_anyone_and_their_membership_stays(erp, bob, request, target):
    them = request.getfixturevalue(target)

    response = remove(client_of(bob), erp, them)

    assert (response.status_code, response.content) == (204, b"")
    assert not TeamMember.objects.filter(team=erp, membership=them).exists()
    assert Membership.objects.active().filter(pk=them.pk).exists()


def test_a_lead_removes_a_member(erp, erin, carol):
    assert remove(client_of(erin), erp, carol).status_code == 204
    assert roster(erp) == {"erin@example.com": "lead"}


def test_a_lead_may_not_remove_another_lead_nor_a_member_anyone(
    erp, erin, carol, payroll_lead
):
    other_lead = person("olga@example.com")
    TeamMember.objects.create(team=erp, membership=other_lead, role=TeamRole.LEAD)
    reader = person("reader@example.com")
    attempts = [
        (erin, other_lead),
        (carol, erin),
        (carol, other_lead),
        (payroll_lead, carol),
        (reader, carol),
    ]
    for caller, target in attempts:
        response = remove(client_of(caller), erp, target)
        assert (response.status_code, response.json()) == (403, REFUSED)
    assert len(roster(erp)) == 3


@pytest.mark.parametrize("leaver", ["erin", "carol"])
def test_anyone_in_a_team_leaves_it(erp, request, leaver):
    them = request.getfixturevalue(leaver)

    response = remove(client_of(them), erp, them)

    assert response.status_code == 204
    assert f"{leaver}@example.com" not in roster(erp)


def test_an_admin_in_a_team_leaves_it_like_anyone(erp, bob):
    TeamMember.objects.create(team=erp, membership=bob, role=TeamRole.MEMBER)

    assert remove(client_of(bob), erp, bob).status_code == 204
    assert "bob@example.com" not in roster(erp)


def test_someone_not_in_the_team_is_a_404_before_the_role(erp, carol, dan):
    """Leaving a team one is not in, and taking out someone who is not in it, as a
    member who could take out nobody."""
    for caller in (dan, carol):
        response = remove(client_of(caller), erp, dan)
        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Membership {dan.pk} is not in team {erp.pk}."},
        )


def test_an_admin_demoted_since_the_request_began_may_not_remove(erp, bob, erin):
    entry = services.team_member(erp, erin.pk)
    Membership.objects.filter(pk=bob.pk).update(role=Membership.Role.MEMBER)

    with pytest.raises(RoleNotAllowed):
        services.remove_team_member(bob, entry, factor=SecondFactor.PROVEN)
    assert roster(erp)["erin@example.com"] == "lead"


def test_a_team_that_is_not_there_is_a_404_before_the_role(carol):
    response = client_of(carol).delete(f"/teams/999999/members/{carol.pk}/")

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Team 999999 not found."},
    )


@pytest.mark.parametrize(
    ("caller", "target", "action", "wording"),
    [
        ("bob", "carol", "team_member_removed", "from"),
        ("carol", "carol", "team_left", "from"),
    ],
)
def test_removing_and_leaving_are_logged(
    erp, request, caplog, caller, target, action, wording
):
    actor, them = request.getfixturevalue(caller), request.getfixturevalue(target)

    with caplog.at_level(logging.INFO, logger="orgs.members"):
        remove(client_of(actor), erp, them)

    (record,) = [r for r in caplog.records if r.getMessage().startswith("team_")]
    assert record.getMessage() == (
        f"{action}: membership {them.pk} {wording} team {erp.pk} (ERP), was member"
    )
    assert (record.actor_id, record.team_id, record.membership_id) == (
        actor.user_id,
        erp.pk,
        them.pk,
    )


# --- a team with no lead ------------------------------------------------------------


@pytest.mark.parametrize("runner", ["owner", "bob"])
@pytest.mark.parametrize("how", ["leaves", "is made a member"])
def test_a_team_left_with_no_lead_is_run_by_the_owner_and_admins(
    erp, bob, erin, carol, dan, request, runner, how
):
    if how == "leaves":
        assert remove(client_of(erin), erp, erin).status_code == 204
    else:
        assert set_role(client_of(bob), erp, erin, "member").status_code == 200
    monitor = create_monitor(None, name="erp-login", team=erp)
    them = client_of(request.getfixturevalue(runner))
    three_days = (timezone.now() + timedelta(days=3)).isoformat()

    assert client_of(carol).get("/teams/").json()["results"][0]["leads"] == []
    assert them.patch(f"/teams/{erp.pk}/", {"name": "ERP systems"}).status_code == 200
    assert add(them, erp, "dan@example.com").status_code == 201
    assert remove(them, erp, dan).status_code == 204
    for change in ({"is_public": True}, {"maintenance_until": three_days}):
        response = them.patch(f"/monitors/{monitor.pk}/", change, format="json")
        assert response.status_code == 200
    assert them.delete(f"/monitors/{monitor.pk}/").status_code == 204
    assert not Monitor.objects.filter(pk=monitor.pk).exists()
    assert Monitor.all_objects.get(pk=monitor.pk).deleted_at is not None


# --- one person in two teams --------------------------------------------------------


def test_dan_in_two_teams_with_a_role_in_each_leaves_one(erp, bob, erin, dan, globex):
    in_globex = membership_of(dan.user, globex)
    with globex:
        create_team("Globex ERP", {in_globex: TeamRole.MEMBER})
    payroll = create_team("Payroll")
    assert add(client_of(erin), erp, "dan@example.com").status_code == 201
    assert add(client_of(bob), payroll, "dan@example.com", "lead").status_code == 201
    as_dan = client_of(dan)

    assert as_dan.get("/t/acme/").json()["teams"] == [
        {"id": erp.pk, "name": "ERP", "role": "member"},
        {"id": payroll.pk, "name": "Payroll", "role": "lead"},
    ]
    # A lead's powers in Payroll, a member's in ERP.
    person("frank@example.com")
    assert add(as_dan, payroll, "frank@example.com").status_code == 201
    assert add(as_dan, erp, "frank@example.com").status_code == 403

    assert remove(as_dan, erp, dan).status_code == 204

    assert as_dan.get("/t/acme/").json()["teams"] == [
        {"id": payroll.pk, "name": "Payroll", "role": "lead"},
    ]
    assert roster(payroll) == {"dan@example.com": "lead", "frank@example.com": "member"}
    assert Membership.objects.filter(pk=in_globex.pk, user=dan.user).exists()
    with globex:
        assert TeamMember.objects.filter(membership=in_globex).exists()


# --- queries ------------------------------------------------------------------------


@pytest.fixture
def crowd(owner):
    """A team led by Lena with `people` members, and Dan in no team: the lead's
    client, the team and Dan."""

    def make(people: int) -> tuple[APIClient, Team, Membership]:
        lead = person("lena@example.com")
        others = {person(f"p{n}@example.com"): TeamRole.MEMBER for n in range(people)}
        team = create_team("Big", {lead: TeamRole.LEAD, **others})
        return client_of(lead), team, person("dan@example.com")

    return make


@pytest.mark.parametrize("people", [1, 20])
def test_adding_takes_the_same_queries_however_many_people(
    crowd, django_assert_num_queries, people
):
    """SET search_path, the token's user with their membership, the team, the
    lead's team roles, a savepoint, the organization's row locked, the caller's
    membership again, the team's row locked, their team roles again, the person by
    email, the audit entry (the lead's account, its INSERT), the INSERT in a
    savepoint of its own, and the two releases."""
    lead, team, _ = crowd(people)

    with django_assert_num_queries(16):
        assert add(lead, team, "dan@example.com").status_code == 201


@pytest.mark.parametrize("people", [1, 20])
def test_removing_takes_the_same_queries_however_many_people(
    crowd, django_assert_num_queries, people
):
    """SET search_path, the token's user with their membership, the team, the
    person's place in it, the lead's team roles, a savepoint, the organization's row
    locked, the caller's membership again, the team's row locked, the place locked,
    their team roles again, the audit entry (the lead's account, its INSERT), the
    DELETE, and the release."""
    lead, team, dan = crowd(people)
    TeamMember.objects.create(team=team, membership=dan, role=TeamRole.MEMBER)

    with django_assert_num_queries(15):
        assert remove(lead, team, dan).status_code == 204


@pytest.mark.parametrize("people", [1, 20])
def test_changing_a_role_takes_the_same_queries_however_many_people(
    bob, crowd, django_assert_num_queries, people
):
    """SET search_path, the token's user with their membership, the team, the
    person's place in it, a savepoint, the organization's row locked, the caller's
    membership again, the team's row locked, the place locked, the audit entry (the
    admin's team roles, read for it alone, their account, its INSERT), the UPDATE,
    and the release."""
    _, team, dan = crowd(people)
    TeamMember.objects.create(team=team, membership=dan, role=TeamRole.MEMBER)
    admin = client_of(bob)

    with django_assert_num_queries(14):
        assert set_role(admin, team, dan, "lead").status_code == 200
