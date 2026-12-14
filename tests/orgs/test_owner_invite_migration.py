"""orgs 0011 lets an invite give owner, once per organization while pending, on a
database that already has admin and member invites (docs/adr/0049). Inside the test's
transaction, which takes the migrations back."""

from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.db import violated_constraint
from orgs.models import Organization

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("orgs", "0010_operator_events")
AFTER = ("orgs", "0011_owner_invites")


def migrate(target: tuple[str, str]) -> None:
    # The rows' deferred foreign key checks, still pending, would refuse ALTER TABLE.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    MigrationExecutor(connection).migrate([target])


def insert(org: Organization, role: str, token_hash: str) -> str | None:
    """Without the model, whose constraints change: the one that refused, or None."""
    now = timezone.now()
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO invites (organization_id, email, role, token_hash,"
                " created_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s)",
                [
                    org.pk,
                    f"{role}@example.com",
                    role,
                    token_hash,
                    now,
                    now + timedelta(7),
                ],
            )
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def roles(org: Organization) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT role FROM invites WHERE organization_id = %s ORDER BY id", [org.pk]
        )
        return [role for (role,) in cursor.fetchall()]


def test_existing_invites_stay_and_an_owner_invite_is_allowed_once(acme):
    migrate(BEFORE)
    assert insert(acme, "admin", "a" * 64) is None
    assert insert(acme, "member", "b" * 64) is None
    assert insert(acme, "owner", "c" * 64) == "ck_invite_role"

    migrate(AFTER)

    assert roles(acme) == ["admin", "member"]
    assert insert(acme, "owner", "c" * 64) is None
    assert insert(acme, "owner", "d" * 64) == "uq_invite_one_pending_owner"
    assert insert(acme, "boss", "e" * 64) == "ck_invite_role"
