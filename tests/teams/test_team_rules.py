"""What Postgres keeps for teams, from any writer: names unique ignoring case and
trimmed, one role per person per team, the people of a team deleted with it. And
what only the services keep: each person of a team is an active member of its
organization (team_member_problems)."""

import pytest
from django.db import IntegrityError, connection, transaction

from accounts.models import User
from core.db import violated_constraint
from orgs import services as orgs
from orgs.models import Membership
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    create_team,
    membership_of,
    team_member_problems,
    use_public,
)

pytestmark = pytest.mark.django_db


def refused(write) -> str | None:
    """The constraint Postgres names when it refuses `write`."""
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        write()
    return violated_constraint(caught.value)


@pytest.fixture
def alice(acme) -> Membership:
    return membership_of(User.objects.create_user("alice@example.com"), acme)


@pytest.mark.parametrize("name", ["ERP", "erp", "Erp"])
def test_a_name_is_taken_whatever_its_case(name):
    create_team("ERP")

    assert refused(lambda: Team.objects.create(name=name)) == "uq_team_name"


def test_a_new_organization_refuses_a_taken_name_by_the_same_constraint():
    """A unique index on lower(name): the clone keeps its name, so the error a
    service maps it to is the same in every organization."""
    org = orgs.create_organization("Later", "later")

    with org:
        create_team("ERP")
        assert refused(lambda: Team.objects.create(name="erp")) == "uq_team_name"


@pytest.mark.parametrize("name", ["", " ERP", "ERP ", " ", "ERP\t", "\nERP"])
def test_a_name_is_trimmed_and_not_empty(name):
    assert refused(lambda: Team.objects.create(name=name)) == "ck_team_name_trimmed"


def test_a_person_has_one_role_per_team(alice):
    erp = create_team("ERP", {alice: TeamRole.MEMBER})

    assert (
        refused(
            lambda: TeamMember.objects.create(
                team=erp, membership=alice, role=TeamRole.LEAD
            )
        )
        == "uq_team_member"
    )


def test_a_team_role_is_lead_or_member(alice):
    erp = create_team("ERP")

    assert (
        refused(
            lambda: TeamMember.objects.create(team=erp, membership=alice, role="owner")
        )
        == "ck_team_member_role"
    )


def test_deleting_a_team_deletes_its_people_in_postgres(alice):
    erp = create_team("ERP", {alice: TeamRole.LEAD})

    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM teams WHERE id = %s", [erp.pk])

    assert not TeamMember.objects.exists()


def test_the_checker_finds_a_team_member_of_another_organization(alice, globex):
    outsider = membership_of(User.objects.create_user("gina@example.com"), globex)
    erp = create_team("ERP", {alice: TeamRole.LEAD, outsider: TeamRole.MEMBER})

    assert team_member_problems() == [
        f"acme: team {erp.pk} -> membership {outsider.pk}"
    ]


def test_the_checker_finds_a_team_member_whose_account_is_gone(alice):
    erp = create_team("ERP", {alice: TeamRole.LEAD})
    assert team_member_problems() == []
    assert alice.user
    alice.user.delete()

    assert team_member_problems() == [f"acme: team {erp.pk} -> membership {alice.pk}"]


def test_deleting_a_membership_in_public_never_touches_a_team(acme, alice):
    """No foreign key from a tenant schema: the delete runs without visiting acme."""
    erp = create_team("ERP", {alice: TeamRole.LEAD})
    use_public()

    Membership.objects.filter(pk=alice.pk).delete()

    with acme:
        assert TeamMember.objects.get(team_id=erp.pk).membership_id == alice.pk
