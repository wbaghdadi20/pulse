"""orgs 0003 to 0006 on a database that has organizations: each gets its own public id
and its schema is renamed from its slug to its id; migrating back renames them again
(docs/adr/0033). Inside the test's transaction: ALTER SCHEMA is rolled back with it."""

from typing import Any

import psycopg
import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from monitors.models import Check
from orgs import services
from orgs.models import Organization
from tests.conftest import create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("orgs", "0002_public_tenant")
UNIQUE = ("orgs", "0005_public_id_unique")
LATEST = ("orgs", "0006_schema_name_is_id")
SLUGS = ["acme", "acme-eu", "globex"]


def migrate(target: tuple[str, str]) -> None:
    # The rows' deferred foreign key checks, still pending, would refuse ALTER TABLE.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    executor = MigrationExecutor(connection)
    executor.migrate([target])


def query(sql: str, *params: str | list[str]) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def rows() -> dict[str, tuple[int, str]]:
    """slug -> (id, schema name), read without the model: its columns change."""
    return {
        slug: (pk, schema)
        for pk, slug, schema in query(
            "SELECT id, slug, schema_name FROM organizations WHERE slug = ANY(%s)",
            SLUGS,
        )
    }


def schemas() -> set[str]:
    return {name for (name,) in query("SELECT nspname FROM pg_namespace")}


def constraint_names(schema: str) -> set[str]:
    return {
        name
        for (name,) in query(
            "SELECT c.conname FROM pg_constraint c"
            " JOIN pg_namespace n ON n.oid = c.connamespace WHERE n.nspname = %s",
            schema,
        )
    }


def has_public_id() -> bool:
    return bool(
        query(
            "SELECT FROM information_schema.columns"
            " WHERE table_name = 'organizations' AND column_name = 'public_id'"
        )
    )


@pytest.fixture
def three_organizations(acme, globex) -> dict[str, tuple[int, str]]:
    """acme, acme-eu and globex, each with a monitor and a check, as the code before
    0003 named their schemas. The test's rollback takes it all back."""
    services.create_organization("Acme EU", "acme-eu", by="test")
    for org in Organization.objects.filter(slug__in=SLUGS):
        with org:
            Check.objects.create(
                monitor=create_monitor(None, name=f"in {org.slug}"),
                checked_at=timezone.now(),
                outcome="up",
                latency_ms=12,
            )
    migrate(BEFORE)
    return rows()


def test_migrating_back_names_each_schema_after_its_slug_again(three_organizations):
    assert {slug: schema for slug, (_, schema) in three_organizations.items()} == {
        "acme": "org_acme",
        "acme-eu": "org_acme_eu",
        "globex": "org_globex",
    }
    assert {"org_acme", "org_acme_eu", "org_globex"} <= schemas()
    assert not has_public_id()


def test_each_schema_is_renamed_to_its_id_with_everything_in_it(three_organizations):
    names_before = {
        slug: constraint_names(schema)
        for slug, (_, schema) in three_organizations.items()
    }

    migrate(LATEST)

    after = rows()
    for slug, (pk, old) in three_organizations.items():
        assert after[slug] == (pk, f"org_{pk}")
        assert old not in schemas()
        assert constraint_names(f"org_{pk}") == names_before[slug]
        ((monitors, checks),) = query(
            f"SELECT (SELECT count(*) FROM org_{pk}.monitors),"
            f" (SELECT count(*) FROM org_{pk}.checks)"
        )
        assert (monitors, checks) == (1, 1)


def test_every_organization_gets_a_public_id_of_its_own(three_organizations):
    migrate(LATEST)

    public_ids = [
        public_id
        for (public_id,) in query("SELECT public_id FROM organizations ORDER BY id")
    ]
    assert None not in public_ids
    assert len(set(public_ids)) == len(public_ids) == Organization.objects.count()


def public_ids() -> dict[str, str]:
    return {
        slug: str(public_id)
        for slug, public_id in query(
            "SELECT slug, public_id FROM organizations WHERE slug = ANY(%s)", SLUGS
        )
    }


def test_undoing_only_the_rename_keeps_every_public_id(three_organizations):
    """Back to 0005, the schemas have their slugs' names again and the public ids,
    which receivers and logs may hold, are the same."""
    migrate(LATEST)
    kept = public_ids()

    migrate(UNIQUE)

    assert {slug: schema for slug, (_, schema) in rows().items()} == {
        "acme": "org_acme",
        "acme-eu": "org_acme_eu",
        "globex": "org_globex",
    }
    assert public_ids() == kept


@pytest.mark.parametrize(
    "obstacle",
    [
        "CREATE FUNCTION public.acme_count() RETURNS bigint LANGUAGE sql"
        " AS 'SELECT count(*) FROM org_acme.monitors'",
        "CREATE FUNCTION public.in_acme() RETURNS int LANGUAGE sql"
        " SET search_path = org_acme AS 'SELECT 1'",
    ],
    ids=["body", "setting"],
)
def test_a_function_that_names_an_old_schema_stops_the_rename(
    three_organizations, obstacle
):
    """Its text would still name org_acme afterwards."""
    migrate(UNIQUE)
    with connection.cursor() as cursor:
        cursor.execute(obstacle)

    with pytest.raises(RuntimeError, match=r"acme: function public\.\w+\(\) names"):
        migrate(LATEST)

    assert rows()["acme"][1] == "org_acme"


def test_a_function_naming_a_longer_schema_does_not_stop_it(three_organizations):
    """org_acme_eu is not org_acme."""
    migrate(UNIQUE)
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION public.eu_only() RETURNS int LANGUAGE sql"
            " SET search_path = org_acme_eu_old AS 'SELECT 1'"
        )

    migrate(LATEST)

    assert rows()["acme"][1] == f"org_{rows()['acme'][0]}"


def test_a_missing_schema_stops_the_rename_naming_it(three_organizations):
    migrate(UNIQUE)
    with connection.cursor() as cursor:
        # Else Postgres refuses to drop a table with a foreign key check pending.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("DROP SCHEMA org_globex CASCADE")

    with pytest.raises(RuntimeError, match="globex: no schema org_globex to rename"):
        migrate(LATEST)


def test_an_existing_target_stops_the_rename_naming_both(three_organizations):
    migrate(UNIQUE)
    target = f"org_{three_organizations['globex'][0]}"
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {target}")

    with pytest.raises(
        RuntimeError, match=f"globex: cannot rename org_globex to {target}, {target}"
    ):
        migrate(LATEST)


def test_a_role_setting_that_names_an_old_schema_stops_the_rename(
    three_organizations,
):
    migrate(UNIQUE)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT format('ALTER ROLE CURRENT_USER IN DATABASE %I"
            " SET search_path = org_acme', current_database())"
        )
        (statement,) = cursor.fetchone()
        cursor.execute(statement)

    with pytest.raises(RuntimeError, match="acme: setting of role .* names"):
        migrate(LATEST)


def test_another_session_on_the_database_stops_the_rename(three_organizations):
    """A process still running would go on using the old names."""
    db = connection.settings_dict
    with psycopg.connect(
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        host=db["HOST"],
        port=db["PORT"],
        application_name="an api still running",
    ):
        with pytest.raises(RuntimeError, match="an api still running from"):
            migrate(LATEST)
