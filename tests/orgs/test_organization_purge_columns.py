"""orgs 0014 adds what a purged organization keeps on its row, and the checks that
keep a purged row cleared and a slug ended only by its release (docs/adr/0059).
Inside the test's transaction, which takes the migrations back."""

from datetime import timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from psycopg import sql

from accounts.models import User
from core.db import violated_constraint
from orgs import purge
from orgs.models import Organization

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("orgs", "0013_organization_deletion")
AFTER = ("orgs", "0014_organization_purge")
COLUMNS = {"purged_at", "slug_held_until", "slug_released_at"}
# What a purged organization's row keeps (ticket 48): the ids, the schema name, the
# dates that restore, purge and release read, and its slug until the release.
KEPT = {
    "id",
    "public_id",
    "schema_name",
    "slug",
    "deleted_at",
    "purge_after",
    "purged_at",
    "slug_held_until",
    "slug_released_at",
}


def migrate(target: tuple[str, str]) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    MigrationExecutor(connection).migrate([target])


def columns() -> dict[str, bool]:
    """Each column of organizations, and whether it takes a null."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, is_nullable = 'YES' FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'organizations'"
        )
        return dict(cursor.fetchall())


def refused(org: Organization, **values: Any) -> str | None:
    """Without the model: the constraint that refused these values, or None."""
    statement = sql.SQL("UPDATE organizations SET {} WHERE id = %s").format(
        sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(name)) for name in values
        )
    )
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement.as_string(), [*values.values(), org.pk])
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def deleted(days_ago: int = 31) -> dict[str, Any]:
    deleted_at = timezone.now() - timedelta(days=days_ago)
    return {"deleted_at": deleted_at, "purge_after": deleted_at + timedelta(30)}


def purged(**values: Any) -> dict[str, Any]:
    """As the purge leaves a row, before its slug is released."""
    now = timezone.now()
    return (
        deleted()
        | purge.ORGANIZATION_CLEARED
        | {"purged_at": now, "slug_held_until": now + timedelta(90)}
        | values
    )


# --- the migration ----------------------------------------------------------------


def test_the_columns_come_and_go_with_the_migration(acme):
    migrate(BEFORE)
    before = columns()
    assert not COLUMNS & before.keys()
    assert not before["slug"]
    assert not before["created_at"]

    migrate(AFTER)
    after = columns()
    assert all(after[name] for name in COLUMNS)
    assert after["slug"]
    assert after["created_at"]

    migrate(BEFORE)
    assert columns() == before
    migrate(AFTER)


def test_going_back_refuses_while_a_row_has_no_slug_or_creation_time(acme):
    """The release before 0014 cannot read such a row: it stays, and the way back
    stops until an operator decides about it."""
    now = timezone.now()
    assert refused(acme, **purged(slug=None, slug_released_at=now)) is None

    with pytest.raises(IntegrityError), transaction.atomic():
        migrate(BEFORE)

    assert columns().keys() >= COLUMNS


def test_a_row_written_as_the_previous_release_writes_it_is_accepted(acme):
    """The previous release knows none of the columns, and always writes a slug and
    a creation time."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO organizations (id, schema_name, name, slug, public_id,"
            " created_at) SELECT n, 'org_' || n, 'Old', 'old', gen_random_uuid(), now()"
            " FROM nextval(pg_get_serial_sequence('organizations', 'id')) AS n"
            " RETURNING purged_at, slug_held_until, slug_released_at"
        )
        assert cursor.fetchone() == (None, None, None)


# --- the checks -------------------------------------------------------------------


def test_a_purged_row_is_deleted_past_its_grace_period_and_cleared(acme):
    assert refused(acme, **purged()) is None


@pytest.mark.parametrize(
    "values",
    [
        {"deleted_at": None, "purge_after": None},
        {"name": "Acme"},
        {"created_at": timezone.now()},
        {"delete_reason": "deleted"},
        {"slug_held_until": None},
    ],
    ids=["not-deleted", "name", "created-at", "delete-reason", "no-hold"],
)
def test_a_purged_row_keeps_nothing_else(acme, values):
    assert refused(acme, **purged(**values)) == "ck_organization_purged"


def test_a_purged_row_names_no_account(acme):
    """deleted_by_id is cleared as well; its own foreign key would accept a real one."""
    account = User.objects.create_user("carol@example.com")
    assert refused(acme, **purged(deleted_by_id=account.pk)) == "ck_organization_purged"


def test_nothing_is_purged_before_its_purge_after(acme):
    grace = deleted(days_ago=1)

    assert refused(acme, **purged(**grace)) == "ck_organization_purged"


def test_only_a_purged_row_lacks_its_creation_time(acme):
    assert refused(acme, created_at=None) == "ck_organization_created_at"


@pytest.mark.parametrize(
    "values",
    [
        {"slug": None},
        {"slug_released_at": timezone.now()},
    ],
    ids=["slug-cleared-unreleased", "released-slug-kept"],
)
def test_a_slug_ends_only_with_its_release(acme, values):
    assert refused(acme, **purged(**values)) == "ck_organization_slug_released"


def test_only_a_purged_row_is_released(acme):
    release = {"slug": None, "slug_released_at": timezone.now()}

    assert refused(acme, **release) == "ck_organization_slug_released"
    assert refused(acme, **deleted(), **release) == "ck_organization_slug_released"
    assert refused(acme, **purged(**release)) is None


def test_a_hold_may_be_set_in_any_state(acme):
    """An operator's hold (hold_slug) is set on an active row too."""
    assert refused(acme, slug_held_until=timezone.now()) is None


def test_released_slugs_never_collide(acme, globex):
    release = {"slug": None, "slug_released_at": timezone.now()}

    assert refused(acme, **purged(**release)) is None
    assert refused(globex, **purged(**release)) is None


# --- what the purge does with each column ------------------------------------------


def test_every_organization_column_is_kept_or_cleared():
    """A column added later says what the purge does with it (ticket 48)."""
    cleared = set(purge.ORGANIZATION_CLEARED)

    assert set(columns()) == KEPT | cleared
    assert not KEPT & cleared
