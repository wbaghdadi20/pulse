"""accounts 0010 and orgs 0015 let a membership end and an account be deactivated
(docs/adr/0014). Inside the test's transaction, which takes the migrations back."""

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from accounts.models import User
from core.db import violated_constraint
from orgs.models import Membership

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = [("orgs", "0014_organization_purge"), ("accounts", "0009_mfa_replaced")]
AFTER = [("orgs", "0015_membership_removed"), ("accounts", "0010_user_is_active")]


def migrate(targets: list[tuple[str, str]]) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    MigrationExecutor(connection).migrate(targets)


def refusal(statement: str, values: list[int | str]) -> str | None:
    """The constraint that refused, or None."""
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement, values)
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


# As the previous release writes them: neither names a new column.
OLD_USER = "INSERT INTO users (email, password_hash, created_at) VALUES (%s, '', now())"
OLD_MEMBERSHIP = (
    "INSERT INTO memberships (user_id, organization_id, role, created_at)"
    " VALUES (%s, %s, 'member', now())"
)


def test_stored_people_stay_active_and_the_previous_release_still_writes(acme):
    migrate(BEFORE)
    assert refusal(OLD_USER, ["carol@example.com"]) is None
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM users WHERE email = 'carol@example.com'")
        ((carol,),) = cursor.fetchall()
    assert refusal(OLD_MEMBERSHIP, [carol, acme.pk]) is None

    migrate(AFTER)

    assert Membership.objects.active().filter(user_id=carol).exists()
    assert refusal(OLD_USER, ["dan@example.com"]) is None
    dan = User.objects.get(email="dan@example.com")
    assert dan.is_active
    assert refusal(OLD_MEMBERSHIP, [dan.pk, acme.pk]) is None
    assert (
        refusal(OLD_MEMBERSHIP, [dan.pk, acme.pk]) == "uq_membership_user_organization"
    )


def test_a_person_joins_again_once_their_membership_ended(acme):
    carol = User.objects.create_user("carol@example.com")
    first = Membership.objects.create(user=carol, organization=acme, role="member")
    Membership.objects.filter(pk=first.pk).update(
        removed_at=first.created_at, user=None, former_user=carol
    )

    assert refusal(OLD_MEMBERSHIP, [carol.pk, acme.pk]) is None


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        # Its account kept: the previous release would let the person in.
        ("removed_at = now(), former_user_id = user_id", "ck_membership_former_user"),
        ("former_user_id = user_id", "ck_membership_former_user"),
        ("removed_by_id = user_id", "ck_membership_removed_by"),
    ],
)
def test_a_membership_has_an_account_or_ended(acme, change, constraint):
    carol = User.objects.create_user("carol@example.com")
    hers = Membership.objects.create(user=carol, organization=acme, role="member")

    assert (
        refusal(f"UPDATE memberships SET {change} WHERE id = %s", [hers.pk])
        == constraint
    )
