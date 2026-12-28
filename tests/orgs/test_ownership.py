"""Transfer of ownership in Acme: Alice the owner hands it to Bob, an admin; Carol is
a member. There is always exactly one owner (docs/adr/0040)."""

import logging
from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import User
from monitors.models import Monitor
from orgs import invites, members
from orgs.errors import InvalidInvite, NotTransferable, RoleNotAllowed
from orgs.models import Invite, Membership
from orgs.policy import SecondFactor
from teams.models import TeamMember, TeamRole
from tests.conftest import (
    client_for,
    contact_problems,
    create_monitor,
    create_team,
    handed,
    membership_of,
    owner_problems,
    team_member_problems,
)
from tests.orgs.conftest import logged_in, person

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
NOT_TRANSFERABLE = {
    "membership_id": [
        "Ownership goes only to another active admin of this organization."
    ]
}


def transfer(caller: Membership, body: object, minutes_since_login: int = 0):
    return logged_in(caller, minutes_since_login).post(
        "/ownership/", body, format="json"
    )


def roles(*people: Membership) -> list[str]:
    for membership in people:
        membership.refresh_from_db()
    return [membership.role for membership in people]


@pytest.fixture(autouse=True)
def rules_hold() -> Iterator[None]:
    yield
    assert owner_problems() == []
    assert contact_problems() == []
    assert team_member_problems() == []


def test_the_owner_hands_it_to_an_admin(alice, bob):
    response = transfer(alice, {"membership_id": bob.pk})

    assert response.status_code == 200
    assert bob.user
    assert response.json() == {
        "id": bob.pk,
        "email": "bob@example.com",
        "role": "owner",
        "joined_at": bob.created_at.isoformat().replace("+00:00", "Z"),
        "invited_by": None,
    }
    assert roles(alice, bob) == [ADMIN, OWNER]


def test_the_former_owner_is_an_admin_from_their_next_request(alice, bob, carol):
    alices = logged_in(alice)

    transfer(alice, {"membership_id": bob.pk})

    assert alices.get("/").json()["role"] == "admin"
    assert alices.get("/members/").status_code == 200
    refused = alices.patch(f"/members/{carol.pk}/", {"role": "admin"}, format="json")
    assert (refused.status_code, refused.json()) == (403, ROLE_NOT_ALLOWED)


def test_the_former_owner_keeps_their_teams_contacts_and_other_organizations(
    alice, bob, globex
):
    assert alice.user
    erp = create_team("ERP", {alice: TeamRole.LEAD})
    monitor = create_monitor(alice, team=erp)
    in_globex = membership_of(alice.user, globex, OWNER)

    transfer(alice, {"membership_id": bob.pk})

    assert TeamMember.objects.get(team=erp, membership=alice).role == TeamRole.LEAD
    assert Monitor.objects.get(pk=monitor.pk).contact_id == alice.pk
    assert roles(in_globex) == [OWNER]


def test_ownership_goes_to_no_one_but_another_active_admin(alice, bob, carol, globex):
    membership_of(User.objects.create_user("globex-owner@example.com"), globex)
    gina = membership_of(User.objects.create_user("gina@example.com"), globex, ADMIN)
    gone = person("gone@example.com", ADMIN)
    assert gone.user
    gone.user.delete()

    for pk in (carol.pk, alice.pk, gina.pk, gone.pk, 999_999, 2**70):
        response = transfer(alice, {"membership_id": pk})
        assert (response.status_code, response.json()) == (400, NOT_TRANSFERABLE), pk
    assert roles(alice, bob, carol, gina) == [OWNER, ADMIN, MEMBER, ADMIN]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({}, {"membership_id": ["This field is required."]}),
        ({"membership_id": None}, {"membership_id": ["This field may not be null."]}),
        ({"membership_id": "bob"}, {"membership_id": ["A valid integer is required."]}),
    ],
)
def test_a_body_that_names_nobody_is_a_400(alice, body, error):
    response = transfer(alice, body)

    assert (response.status_code, response.json()) == (400, error)


@pytest.mark.parametrize("who", ["bob", "carol"])
def test_an_admin_or_a_member_hears_about_the_role_before_the_password_or_the_body(
    request, alice, bob, who
):
    caller = request.getfixturevalue(who)

    for body in ({"membership_id": bob.pk}, {}):
        response = transfer(caller, body, minutes_since_login=10)
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert roles(alice, bob) == [OWNER, ADMIN]


def test_the_owner_needs_a_recent_password_before_the_body_is_read(alice, bob):
    for body in ({"membership_id": bob.pk}, {}):
        response = transfer(alice, body, minutes_since_login=10)
        assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)
    assert roles(alice, bob) == [OWNER, ADMIN]


def test_anyone_may_ask_what_the_route_allows(carol):
    assert logged_in(carol).options("/ownership/").status_code == 200


def test_a_caller_who_is_no_longer_the_owner_is_refused_in_the_service(alice, bob):
    """The role is read again under the organization's lock."""
    Membership.objects.filter(pk=alice.pk).update(role=ADMIN)
    Membership.objects.filter(pk=bob.pk).update(role=OWNER)

    with pytest.raises(RoleNotAllowed):
        members.transfer_ownership(alice, bob.pk, factor=SecondFactor.PROVEN)


def test_nothing_changes_when_the_target_is_refused(alice, bob, carol):
    pending = invites.create_invite(
        alice,
        "dan@example.com",
        ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    ).invite

    with pytest.raises(NotTransferable):
        members.transfer_ownership(alice, carol.pk, factor=SecondFactor.PROVEN)

    pending.refresh_from_db()
    assert pending.revoked_at is None
    assert roles(alice, bob, carol) == [OWNER, ADMIN, MEMBER]


# --- the former owner's invites ----------------------------------------------------


def test_the_former_owners_admin_invites_are_revoked_and_their_member_invites_work(
    alice, bob
):
    admin_invite = invites.create_invite(
        alice,
        "dan@example.com",
        ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    member_invite = invites.create_invite(
        alice,
        "erin@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )

    transfer(alice, {"membership_id": bob.pk})

    with pytest.raises(InvalidInvite):
        invites.accept_invite(
            User.objects.create_user("dan@example.com"), handed(admin_invite)
        )
    joined = invites.accept_invite(
        User.objects.create_user("erin@example.com"), handed(member_invite)
    )
    assert joined.role == MEMBER


def test_the_former_owners_admin_invite_token_answers_the_one_400(alice, bob):
    made = invites.create_invite(
        alice,
        "dan@example.com",
        ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    dan = client_for(User.objects.create_user("dan@example.com"))

    transfer(alice, {"membership_id": bob.pk})

    response = dan.post("/invites/accept", {"token": handed(made)})
    assert (response.status_code, response.json()) == (
        400,
        {"token": ["This invite is not valid."]},
    )


def test_used_expired_and_revoked_admin_invites_are_left_as_they_are(alice, bob):
    made = {
        state: invites.create_invite(
            alice,
            f"{state}@example.com",
            ADMIN,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        ).invite
        for state in ("used", "expired", "revoked")
    }
    long_ago = timezone.now() - timedelta(days=30)
    Invite.objects.filter(pk=made["used"].pk).update(used_at=long_ago)
    Invite.objects.filter(pk=made["expired"].pk).update(expires_at=long_ago)
    Invite.objects.filter(pk=made["revoked"].pk).update(revoked_at=long_ago)
    before = {
        i.pk: (i.used_at, i.expires_at, i.revoked_at) for i in Invite.objects.all()
    }

    transfer(alice, {"membership_id": bob.pk})

    after = {
        i.pk: (i.used_at, i.expires_at, i.revoked_at) for i in Invite.objects.all()
    }
    assert after == before


def test_another_admins_invites_are_not_touched(alice, bob):
    bobs = invites.create_invite(
        bob, "dan@example.com", MEMBER, recent_password=True, factor=SecondFactor.PROVEN
    )
    others = person("frank@example.com", ADMIN)
    franks = invites.create_invite(
        others,
        "erin@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )

    transfer(alice, {"membership_id": bob.pk})

    assert not Invite.objects.filter(
        pk__in=[bobs.invite.pk, franks.invite.pk], revoked_at__isnull=False
    ).exists()


def test_the_transfer_logs_one_line_with_the_count_of_revoked_invites(
    alice, bob, caplog
):
    caplog.set_level(logging.INFO, logger="orgs.members")
    invites.create_invite(
        alice,
        "dan@example.com",
        ADMIN,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )

    transfer(alice, {"membership_id": bob.pk})

    (line,) = [
        r for r in caplog.records if getattr(r, "action", "") == "ownership_transferred"
    ]
    assert alice.user
    assert (
        line.actor_id,
        line.previous_owner_membership_id,
        line.owner_membership_id,
        line.invites_revoked,
        line.organization,
    ) == (alice.user.pk, alice.pk, bob.pk, 1, "acme")
    assert "dan@example.com" not in line.getMessage()
