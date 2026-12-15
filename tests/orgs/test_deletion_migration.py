"""orgs 0013 adds what a deleted organization keeps on its row, and two checks that
keep those columns consistent (docs/adr/0061). Inside the test's transaction, which
takes the migrations back."""

from datetime import datetime, timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from accounts.models import User
from core.db import violated_constraint
from orgs.models import DELETED_BY_FOREIGN_KEY, Organization

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("orgs", "0012_invite_mail")
AFTER = ("orgs", "0013_organization_deletion")
COLUMNS = {"deleted_at", "purge_after", "deleted_by_id", "delete_reason"}


def migrate(target: tuple[str, str]) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    MigrationExecutor(connection).migrate([target])


def columns() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'organizations'"
        )
        return {name for (name,) in cursor.fetchall()}


def update(
    org: Organization,
    deleted_at: datetime | None = None,
    purge_after: datetime | None = None,
    delete_reason: str | None = None,
) -> str | None:
    """Without the model: the constraint that refused, or None."""
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE organizations SET deleted_at = %s, purge_after = %s,"
                " delete_reason = %s WHERE id = %s",
                [deleted_at, purge_after, delete_reason, org.pk],
            )
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def test_the_columns_come_and_go_with_the_migration(acme):
    migrate(BEFORE)
    assert not COLUMNS & columns()

    migrate(AFTER)
    assert COLUMNS <= columns()

    migrate(BEFORE)
    assert not COLUMNS & columns()
    migrate(AFTER)


def test_a_row_written_as_the_previous_release_writes_it_is_accepted(acme):
    """The previous release knows none of the columns: its rows leave them null."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO organizations (id, schema_name, name, slug, public_id,"
            " created_at) SELECT n, 'org_' || n, 'Old', 'old', gen_random_uuid(), now()"
            " FROM nextval(pg_get_serial_sequence('organizations', 'id')) AS n"
            " RETURNING deleted_at, purge_after, deleted_by_id, delete_reason"
        )
        assert cursor.fetchone() == (None, None, None, None)


def test_deleted_at_and_purge_after_are_set_together(acme):
    now = timezone.now()

    assert update(acme, deleted_at=now) == "ck_organization_deleted"
    assert update(acme, purge_after=now) == "ck_organization_deleted"
    assert update(acme, now, now + timedelta(30)) is None


def test_a_reason_is_a_known_one_on_a_deleted_organization_only(acme):
    now = timezone.now()
    later = now + timedelta(30)

    assert update(acme, delete_reason="deleted") == "ck_organization_delete_reason"
    assert update(acme, now, later, "bored") == "ck_organization_delete_reason"
    assert update(acme, now, later, "last_member_left") is None
    # The purge may clear the reason; the row stays deleted.
    assert update(acme, now, later) is None


def test_deleting_the_account_that_deleted_it_empties_the_column(acme):
    """By Django or in SQL, as restore-tenant's undo deletes accounts."""
    django, sql = (User.objects.create_user(f"{n}@example.com") for n in "ab")
    for user, delete in (
        (django, lambda: User.objects.filter(pk=django.pk).delete()),
        (sql, lambda: raw("DELETE FROM users WHERE id = %s", sql.pk)),
    ):
        raw(
            "UPDATE organizations SET deleted_by_id = %s WHERE id = %s",
            user.pk,
            acme.pk,
        )

        delete()

        acme.refresh_from_db()
        assert acme.deleted_by_id is None


def test_the_column_names_an_existing_account_at_commit(acme):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        raw("UPDATE organizations SET deleted_by_id = -1 WHERE id = %s", acme.pk)
        check_now()

    assert violated_constraint(refused.value) == DELETED_BY_FOREIGN_KEY


def test_the_account_may_come_after_the_organization_in_one_transaction(acme):
    """As restore-tenant inserts them: organizations, then users."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval(pg_get_serial_sequence('users', 'id'))")
        (later,) = cursor.fetchone()

    with transaction.atomic():
        raw("UPDATE organizations SET deleted_by_id = %s WHERE id = %s", later, acme.pk)
        User(id=later, email="later@example.com").save()
        check_now()

    acme.refresh_from_db()
    assert acme.deleted_by_id == later


def check_now() -> None:
    """The test's transaction never commits: run the deferred check here."""
    with connection.cursor() as cursor:
        cursor.execute(f"SET CONSTRAINTS {DELETED_BY_FOREIGN_KEY} IMMEDIATE")


def raw(statement: str, *params: int) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
