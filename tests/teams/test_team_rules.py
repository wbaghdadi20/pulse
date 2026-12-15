"""What Postgres keeps for teams, from any writer: names unique ignoring case and
trimmed, one role per person per team, the people of a team deleted with it, and a
team that still has monitors never deleted. And what only the services keep: each
person of a team is an active member of its organization (team_member_problems)."""

from decimal import Decimal

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError

from accounts.models import User
from core.db import violated_constraint
from monitors.models import TEAM_FOREIGN_KEY, Monitor
from orgs import services as orgs
from orgs.models import Membership
from orgs.template import TEMPLATE_SCHEMA
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    create_monitor,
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
    org = orgs.create_organization("Later", "later", by="test")

    with org:
        create_team("ERP")
        assert refused(lambda: Team.objects.create(name="erp")) == "uq_team_name"


@pytest.mark.parametrize("name", ["", " ERP", "ERP ", " ", "ERP\t", "\nERP"])
def test_a_name_is_trimmed_and_not_empty(name):
    assert refused(lambda: Team.objects.create(name=name)) == "ck_team_name_trimmed"


@pytest.mark.parametrize("target", [Decimal("89.999"), Decimal("100")])
def test_a_target_is_between_90_and_99_999(team, target):
    def write() -> None:
        Team.objects.filter(pk=team.pk).update(availability_target=target)

    assert refused(write) == "ck_team_availability_target_range"


def test_a_new_organization_has_both_target_constraints():
    org = orgs.create_organization("Later", "later", by="test")

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT con.conname FROM pg_constraint con"
            " JOIN pg_namespace ns ON ns.oid = con.connamespace"
            " WHERE ns.nspname = %s AND con.conname LIKE %s ORDER BY 1",
            [org.schema_name, "ck_%_availability_target_range"],
        )
        names = [name for (name,) in cursor.fetchall()]

    assert names == [
        "ck_monitor_availability_target_range",
        "ck_team_availability_target_range",
    ]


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


def test_a_team_with_a_monitor_is_not_deleted(team):
    create_monitor(team=team)

    with pytest.raises(ProtectedError):
        team.delete()

    assert Team.objects.filter(pk=team.pk).exists()


def test_nor_by_a_delete_that_skips_django_once_the_foreign_key_is_immediate(team):
    monitor = create_monitor(team=team)

    def delete() -> None:
        with connection.cursor() as cursor:
            cursor.execute(f'SET CONSTRAINTS "{TEAM_FOREIGN_KEY}" IMMEDIATE')
            cursor.execute("DELETE FROM teams WHERE id = %s", [team.pk])

    assert refused(delete) == TEAM_FOREIGN_KEY
    assert Monitor.objects.get(pk=monitor.pk).team == team


def constraint_named(schema: str, name: str) -> tuple[str, str] | None:
    """(table, schema.table it references) of a foreign key of this name in the
    schema."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tbl.relname, ref_ns.nspname || '.' || ref.relname"
            " FROM pg_constraint con"
            " JOIN pg_namespace ns ON ns.oid = con.connamespace"
            " JOIN pg_class tbl ON tbl.oid = con.conrelid"
            " JOIN pg_class ref ON ref.oid = con.confrelid"
            " JOIN pg_namespace ref_ns ON ref_ns.oid = ref.relnamespace"
            " WHERE ns.nspname = %s AND con.conname = %s AND con.contype = 'f'",
            [schema, name],
        )
        found = cursor.fetchone()
    return None if found is None else (found[0], found[1])


def test_the_foreign_key_name_is_djangos_and_names_it_in_the_template():
    with connection.schema_editor() as editor:
        djangos = editor._fk_constraint_name(  # type: ignore[attr-defined]
            Monitor, Monitor._meta.get_field("team"), "_fk_%(to_table)s_%(to_column)s"
        )

    assert str(djangos).strip('"') == TEAM_FOREIGN_KEY
    assert constraint_named(TEMPLATE_SCHEMA, TEAM_FOREIGN_KEY) == (
        "monitors",
        f"{TEMPLATE_SCHEMA}.teams",
    )


def test_a_new_organization_keeps_the_foreign_key_name():
    org = orgs.create_organization("Later", "later", by="test")

    assert constraint_named(org.schema_name, TEAM_FOREIGN_KEY) == (
        "monitors",
        f"{org.schema_name}.teams",
    )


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
