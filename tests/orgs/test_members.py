"""The member list, promotion and demotion in Acme: Alice the owner, Bob an admin,
Carol a member. Who may do what: orgs/policy.py."""

import logging
from typing import Any

import pytest

from accounts.models import User
from orgs import invites, members
from orgs.errors import InvalidInvite, OwnerRoleFixed, RoleNotAllowed
from orgs.models import Invite, Membership
from orgs.policy import SecondFactor
from teams.models import TeamMember, TeamRole
from tests.conftest import create_team, handed, membership_of, owner_problems
from tests.orgs.conftest import logged_in

pytestmark = pytest.mark.django_db

OWNER, ADMIN, MEMBER = (
    Membership.Role.OWNER,
    Membership.Role.ADMIN,
    Membership.Role.MEMBER,
)
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}


def entry(membership: Membership, invited_by: str | None = None) -> dict[str, Any]:
    assert membership.user is not None
    return {
        "id": membership.pk,
        "email": membership.user.email,
        "role": membership.role,
        "joined_at": membership.created_at.isoformat().replace("+00:00", "Z"),
        "invited_by": invited_by,
    }


def set_role(client, pk, role):
    return client.patch(f"/members/{pk}/", {"role": role}, format="json")


def role_of(membership: Membership) -> str:
    membership.refresh_from_db()
    return membership.role


# The member list.


def test_owner_and_admin_list_the_members_by_id(alice, bob, carol):
    Membership.objects.filter(pk=carol.pk).update(invited_by=bob.user)
    carol.refresh_from_db()

    for client in (logged_in(alice), logged_in(bob)):
        response = client.get("/members/")
        assert response.status_code == 200
        assert response.json() == {
            "count": 3,
            "next": None,
            "previous": None,
            "results": [entry(alice), entry(bob), entry(carol, "bob@example.com")],
        }


@pytest.mark.parametrize("team_role", [None, TeamRole.MEMBER, TeamRole.LEAD])
def test_a_member_may_not_list_them_whatever_their_teams(carol, team_role):
    if team_role:
        create_team("ERP", {carol: team_role})

    response = logged_in(carol).get("/members/")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_the_list_holds_this_organizations_active_members_only(alice, globex):
    membership_of(User.objects.create_user("gina@example.com"), globex)
    gone = membership_of(User.objects.create_user("gone@example.com"), role=MEMBER)
    assert gone.user is not None
    gone.user.delete()

    page = logged_in(alice).get("/members/").json()

    assert [m["email"] for m in page["results"]] == ["alice@example.com"]


def test_the_list_takes_the_same_queries_for_2_and_for_20_members(
    alice, bob, django_assert_num_queries
):
    client = logged_in(alice)
    Membership.objects.filter(pk=bob.pk).update(invited_by=alice.user)
    with django_assert_num_queries(4):  # search_path, membership, COUNT, the page
        client.get("/members/")
    for n in range(18):
        membership_of(User.objects.create_user(f"m{n}@example.com"), role=MEMBER)
    with django_assert_num_queries(4):
        assert client.get("/members/").json()["count"] == 20


# Promotion and demotion.


def test_the_owner_promotes_a_member_and_demotes_an_admin(alice, bob, carol):
    client = logged_in(alice)

    promoted = set_role(client, carol.pk, "admin")
    demoted = set_role(client, bob.pk, "member")

    assert (promoted.status_code, promoted.json()) == (
        200,
        {**entry(carol), "role": "admin"},
    )
    assert demoted.status_code == 200
    assert (role_of(carol), role_of(bob)) == (ADMIN, MEMBER)
    assert owner_problems() == []


def test_the_same_role_again_changes_nothing(alice, bob):
    response = set_role(logged_in(alice), bob.pk, "admin")

    assert (response.status_code, response.json()["role"]) == (200, "admin")
    assert role_of(bob) == ADMIN


@pytest.mark.parametrize("role", ["admin", "member"])
def test_an_admin_may_not_change_roles(bob, carol, role):
    other_admin = membership_of(User.objects.create_user("dan@example.com"), role=ADMIN)

    for target in (carol, other_admin):
        response = set_role(logged_in(bob), target.pk, role)
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert (role_of(carol), role_of(other_admin)) == (MEMBER, ADMIN)


def test_an_admin_hears_about_the_role_not_the_password(bob, carol):
    response = set_role(logged_in(bob, minutes_since_login=10), carol.pk, "admin")

    assert response.json() == ROLE_NOT_ALLOWED


def test_a_member_and_a_lead_may_not_change_roles(alice, carol):
    create_team("ERP", {carol: TeamRole.LEAD})

    response = set_role(logged_in(carol), alice.pk, "member")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_the_owner_needs_a_recent_password(alice, carol):
    response = set_role(logged_in(alice, minutes_since_login=10), carol.pk, "admin")

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)
    assert role_of(carol) == MEMBER


def test_owner_is_not_a_role_to_set(alice, carol):
    response = set_role(logged_in(alice), carol.pk, "owner")

    assert response.status_code == 400
    assert response.json() == {"role": ['"owner" is not a valid choice.']}
    assert role_of(carol) == MEMBER


def test_the_owners_own_role_changes_only_by_a_transfer(alice):
    response = set_role(logged_in(alice), alice.pk, "member")

    assert response.status_code == 400
    assert response.json() == {
        "role": ["Only a transfer of ownership makes or unmakes an owner."]
    }
    assert role_of(alice) == OWNER
    assert owner_problems() == []


def test_an_unknown_or_another_organizations_member_is_a_404(alice, globex):
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)

    for pk in (gina.pk, gina.pk + 1000):
        response = set_role(logged_in(alice), pk, "admin")
        assert (response.status_code, response.json()) == (
            404,
            {"detail": f"Member {pk} not found."},
        )
    assert role_of(gina) == OWNER


def test_a_demoted_admins_next_request_has_a_members_access(alice, bob):
    bobs = logged_in(bob)
    assert bobs.get("/members/").status_code == 200

    set_role(logged_in(alice), bob.pk, "member")

    assert bobs.get("/members/").json() == ROLE_NOT_ALLOWED
    assert bobs.get("/").json()["role"] == "member"


def test_demoting_an_admin_revokes_their_pending_invites_and_no_one_elses(alice, bob):
    theirs = invites.create_invite(
        bob, "dan@example.com", MEMBER, recent_password=True, factor=SecondFactor.PROVEN
    )
    used = invites.create_invite(
        bob,
        "erin@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    Invite.objects.filter(pk=used.invite.pk).update(used_at=used.invite.created_at)
    alices = invites.create_invite(
        alice,
        "frank@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )

    set_role(logged_in(alice), bob.pk, "member")

    states = {
        i.pk: (i.revoked_at is not None, i.used_at is not None)
        for i in Invite.objects.all()
    }
    assert states == {
        theirs.invite.pk: (True, False),
        used.invite.pk: (False, True),
        alices.invite.pk: (False, False),
    }
    dan = User.objects.create_user("dan@example.com")
    with pytest.raises(InvalidInvite):
        invites.accept_invite(dan, handed(theirs))


def test_demoting_an_admin_here_keeps_their_invites_of_another_organization(
    alice, bob, globex
):
    assert bob.user is not None
    membership_of(User.objects.create_user("gina@example.com"), globex, OWNER)
    in_globex = membership_of(bob.user, globex, ADMIN)
    theirs = invites.create_invite(
        in_globex,
        "dan@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )

    set_role(logged_in(alice), bob.pk, "member")

    theirs.invite.refresh_from_db()
    assert theirs.invite.revoked_at is None
    assert role_of(in_globex) == ADMIN


def test_promoting_keeps_their_teams(alice, carol):
    erp = create_team("ERP", {carol: TeamRole.LEAD})

    set_role(logged_in(alice), carol.pk, "admin")

    assert list(TeamMember.objects.values_list("team", "membership", "role")) == [
        (erp.pk, carol.pk, TeamRole.LEAD)
    ]


def test_the_service_itself_makes_no_owner(alice, carol):
    with pytest.raises(OwnerRoleFixed):
        members.change_role(alice, carol.pk, OWNER, factor=SecondFactor.PROVEN)

    assert role_of(carol) == MEMBER
    assert owner_problems() == []


def test_the_lists_of_people_are_kept_by_no_cache(alice):
    for path in ("/members/", "/invites/"):
        assert logged_in(alice).get(path)["Cache-Control"] == "no-store", path


def test_the_role_is_read_again_inside_the_transaction(alice, carol):
    """Alice is the owner when her request is let in; if she were not by the time
    the service runs, it refuses."""
    Membership.objects.filter(pk=alice.pk).update(role=ADMIN)

    with pytest.raises(RoleNotAllowed):
        members.change_role(alice, carol.pk, ADMIN, factor=SecondFactor.PROVEN)

    assert role_of(carol) == MEMBER


def test_each_change_logs_one_line(alice, bob, caplog):
    caplog.set_level(logging.INFO)

    set_role(logged_in(alice), bob.pk, "member")

    (line,) = [
        r for r in caplog.records if getattr(r, "action", "") == "member_role_changed"
    ]
    assert (line.actor_id, line.target) == (
        alice.user_id,
        f"membership {bob.pk} to member, 0 invites revoked",
    )
