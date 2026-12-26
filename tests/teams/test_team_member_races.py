"""Changes to a team's people on two connections at once. Each takes the
organization's row first, then reads the caller again, then the team's row, so
the second waits and then judges what the first committed. The rows are
committed for the other connection to see them, so there is no test transaction:
the fixtures clean up."""

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from rest_framework.test import APIClient

from accounts.models import User
from orgs import members
from orgs.models import Membership, Organization
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    client_for,
    create_team,
    delete_with_events,
    membership_of,
    owner_problems,
    team_member_problems,
)
from tests.teams.test_team_delete_race import while_the_first_holds

EMAILS = {
    "owner": "race-owner@example.com",
    "lead": "race-lead@example.com",
    "dan": "race-dan@example.com",
    "reader": "race-reader@example.com",
}
ROLES = {"owner": Membership.Role.OWNER}
REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}
NO_SUCH_MEMBER = {"email": ["No active member of this organization has this email."]}


@dataclass(frozen=True)
class People:
    """The owner on two sessions, ERP's lead, a member in no team, Dan to add,
    and ERP."""

    owner: APIClient
    owner_again: APIClient
    lead: APIClient
    reader: APIClient
    dan: Membership
    lead_membership: Membership
    team: Team


@pytest.fixture
def at_once(committed) -> Iterator[People]:
    users = {name: User.objects.create_user(email) for name, email in EMAILS.items()}
    try:
        people = {
            name: membership_of(user, role=ROLES.get(name, Membership.Role.MEMBER))
            for name, user in users.items()
        }
        yield People(
            client_for(users["owner"]),
            client_for(users["owner"]),
            client_for(users["lead"]),
            client_for(users["reader"]),
            people["dan"],
            people["lead"],
            create_team("ERP", {people["lead"]: TeamRole.LEAD}),
        )
        assert team_member_problems() == []
        assert owner_problems() == []
    finally:
        Membership.objects.filter(user__in=users.values()).delete()
        Membership.objects.filter(organization=committed, user=None).delete()
        for user in User.objects.filter(email__in=EMAILS.values()):
            delete_with_events(user)


def add(client: APIClient, team: Team, email: str, role: str = "member"):
    return client.post(
        f"/teams/{team.pk}/members/", {"email": email, "role": role}, format="json"
    )


def test_the_same_person_added_on_two_connections_is_one_201_and_one_409(at_once):
    def first() -> None:
        response = add(at_once.owner, at_once.team, EMAILS["dan"])
        assert response.status_code == 201

    answer = while_the_first_holds(
        first, lambda: add(at_once.owner_again, at_once.team, EMAILS["dan"], "lead")
    )

    assert (answer.status_code, answer.json()) == (
        409,
        {"detail": f"{EMAILS['dan']} is already in this team."},
    )
    assert TeamMember.objects.get(membership=at_once.dan).role == TeamRole.MEMBER


def test_a_lead_made_a_member_while_their_add_waits_is_refused(at_once):
    def demote() -> None:
        response = at_once.owner.patch(
            f"/teams/{at_once.team.pk}/members/{at_once.lead_membership.pk}/",
            {"role": "member"},
            format="json",
        )
        assert response.status_code == 200

    answer = while_the_first_holds(
        demote, lambda: add(at_once.lead, at_once.team, EMAILS["dan"])
    )

    assert (answer.status_code, answer.json()) == (403, REFUSED)
    assert not TeamMember.objects.filter(membership=at_once.dan).exists()


def test_a_member_removed_while_being_added_is_a_400(at_once):
    """Their account is gone: the membership stays, no longer active."""

    def remove_from_the_organization() -> None:
        members.lock_organization(Organization.objects.get(slug="acme").pk)
        delete_with_events(User.objects.filter(email=EMAILS["dan"]))

    answer = while_the_first_holds(
        remove_from_the_organization,
        lambda: add(at_once.owner_again, at_once.team, EMAILS["dan"]),
    )

    assert (answer.status_code, answer.json()) == (400, NO_SUCH_MEMBER)
    assert not TeamMember.objects.filter(membership=at_once.dan).exists()


def test_someone_added_to_a_team_being_deleted_is_a_404(at_once):
    def delete() -> None:
        assert at_once.owner.delete(f"/teams/{at_once.team.pk}/").status_code == 204

    answer = while_the_first_holds(
        delete, lambda: add(at_once.owner_again, at_once.team, EMAILS["dan"])
    )

    assert (answer.status_code, answer.json()) == (
        404,
        {"detail": f"Team {at_once.team.pk} not found."},
    )
    assert not Team.objects.exists()
    assert not TeamMember.objects.exists()


def test_a_team_deleted_while_someone_is_added_takes_them_with_it(at_once):
    def first() -> None:
        response = add(at_once.owner, at_once.team, EMAILS["dan"])
        assert response.status_code == 201

    answer = while_the_first_holds(
        first, lambda: at_once.owner_again.delete(f"/teams/{at_once.team.pk}/")
    )

    assert answer.status_code == 204
    assert not TeamMember.objects.exists()


@pytest.mark.parametrize("method", ["post", "patch", "delete"])
def test_a_caller_who_may_not_act_never_waits_for_the_organizations_lock(
    at_once, method
):
    place = f"/teams/{at_once.team.pk}/members/{at_once.lead_membership.pk}/"
    calls = {
        "post": lambda: add(at_once.reader, at_once.team, EMAILS["dan"]),
        "patch": lambda: at_once.reader.patch(place, {"role": "member"}),
        "delete": lambda: at_once.reader.delete(place),
    }

    def hold_the_lock() -> None:
        members.lock_organization(Organization.objects.get(slug="acme").pk)

    answer = while_the_first_holds(hold_the_lock, calls[method], second_waits=False)

    assert (answer.status_code, answer.json()) == (403, REFUSED)


def test_a_member_made_lead_while_a_lead_removes_them_stays(at_once):
    """The place is read again under the locks: a lead's removal needs an admin."""
    TeamMember.objects.create(
        team=at_once.team, membership=at_once.dan, role=TeamRole.MEMBER
    )
    place = f"/teams/{at_once.team.pk}/members/{at_once.dan.pk}/"

    def promote() -> None:
        response = at_once.owner.patch(place, {"role": "lead"}, format="json")
        assert response.status_code == 200

    answer = while_the_first_holds(promote, lambda: at_once.lead.delete(place))

    assert (answer.status_code, answer.json()) == (403, REFUSED)
    assert TeamMember.objects.get(membership=at_once.dan).role == TeamRole.LEAD
