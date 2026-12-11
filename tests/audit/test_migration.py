"""audit 0001 in every organization and the template, both ways, and never in
public."""

import pytest
from django.core.management import call_command
from django.db import connection

from orgs import template
from orgs.template import TEMPLATE_SCHEMA

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

CHECKS = {
    "ck_audit_event_actor_role",
    "ck_audit_event_team_role",
    "ck_audit_event_changes_object",
}
INDEXES = {
    "audit_events_at_id_idx",
    "audit_events_actor_at_idx",
    "audit_events_subject_at_idx",
    "audit_events_target_at_idx",
}


def has_table(schema: str, table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{schema}.{table}"])
        return bool(cursor.fetchone() != (None,))


def checks_of(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint c JOIN pg_namespace n"
            " ON n.oid = c.connamespace WHERE n.nspname = %s AND c.contype = 'c'"
            " AND conrelid = to_regclass(%s)",
            [schema, f"{schema}.audit_events"],
        )
        return {name for (name,) in cursor.fetchall()}


def indexes_of(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = %s"
            " AND tablename = 'audit_events'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def test_every_organization_and_the_template_have_the_table_and_public_not(
    acme, globex
):
    for schema in (acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA):
        assert has_table(schema, "audit_events"), schema
        assert checks_of(schema) == CHECKS, schema
        assert INDEXES <= indexes_of(schema), schema
    assert not has_table("public", "audit_events")


def test_the_table_undoes_and_applies_again(acme, globex):
    schemas = [acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA]

    for schema in schemas:
        call_command(
            "migrate_schemas", "audit", "zero", schema_name=schema, verbosity=0
        )

    assert not any(has_table(schema, "audit_events") for schema in schemas)
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(has_table(schema, "audit_events") for schema in schemas)
    assert template.template_is_current()
