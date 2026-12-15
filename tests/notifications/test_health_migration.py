"""notifications 0008 on two organizations and the template: their destinations come
out untested, the previous release's insert still works on the new columns, and it
all undoes."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("notifications", "0007_destination_purged")
NEW = {
    "last_ping_at",
    "last_ping_status_code",
    "last_ping_ms",
    "last_ping_error",
    "last_outcome",
    "last_outcome_at",
    "last_outcome_reason",
    "health_since",
}


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall()) if cursor.description else []


def columns(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'destinations'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def insert_as_before(org: Organization, name: str) -> None:
    """A mailbox, written by the previous release's model."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        old.get_model("notifications", "Destination").objects.create(
            scope="organization", name=name, type="email", config={"to": "a@b.test"}
        )


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
        insert_as_before(org, "before")
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_destinations_come_out_untested_and_the_old_insert_still_works(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        insert_as_before(org, "after")
        assert query(
            org.schema_name,
            "SELECT name, last_outcome, last_outcome_at, health_since, last_ping_error"
            " FROM {}.destinations WHERE name IN ('before', 'after') ORDER BY name",
        ) == [("after", "", None, None, ""), ("before", "", None, None, "")]
    assert NEW <= columns(TEMPLATE_SCHEMA)


def test_it_undoes_and_applies_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    for schema in (*[o.schema_name for o in organizations], TEMPLATE_SCHEMA):
        migrate_back(schema)
        assert not NEW & columns(schema)

    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in (*[o.schema_name for o in organizations], TEMPLATE_SCHEMA):
        assert NEW <= columns(schema)
