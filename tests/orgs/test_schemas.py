"""A new organization's schema is the template's, down to constraint and index names."""

import pytest
from django.db import connection

from apikeys.models import API_KEY_TEAM_FOREIGN_KEY
from orgs import services, template
from orgs.template import TEMPLATE_SCHEMA, restore_constraint_names

pytestmark = pytest.mark.django_db

# Each object's name and definition, with the schema's own name taken out of it.
CATALOG = {
    "constraints": """
        SELECT cls.relname, con.conname, con.contype,
               replace(pg_get_constraintdef(con.oid), %(schema)s || '.', '')
        FROM pg_constraint con
        JOIN pg_class cls ON cls.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = con.connamespace
        WHERE ns.nspname = %(schema)s
    """,
    "indexes": """
        SELECT tablename, indexname, replace(indexdef, %(schema)s || '.', '')
        FROM pg_indexes WHERE schemaname = %(schema)s
    """,
    "columns": """
        SELECT table_name, column_name, data_type, is_nullable, is_identity,
               column_default
        FROM information_schema.columns WHERE table_schema = %(schema)s
    """,
    "triggers": """
        SELECT cls.relname, trg.tgname,
               replace(pg_get_triggerdef(trg.oid), %(schema)s || '.', '')
        FROM pg_trigger trg
        JOIN pg_class cls ON cls.oid = trg.tgrelid
        JOIN pg_namespace ns ON ns.oid = cls.relnamespace
        WHERE ns.nspname = %(schema)s AND NOT trg.tgisinternal
    """,
    "functions": """
        SELECT pro.proname, replace(pg_get_functiondef(pro.oid), %(schema)s || '.', '')
        FROM pg_proc pro JOIN pg_namespace ns ON ns.oid = pro.pronamespace
        WHERE ns.nspname = %(schema)s
    """,
}


def catalog(schema: str) -> dict[str, set[tuple[object, ...]]]:
    found = {}
    with connection.cursor() as cursor:
        for kind, query in CATALOG.items():
            cursor.execute(query, {"schema": schema})
            found[kind] = set(cursor.fetchall())
    return found


def test_a_new_organizations_schema_matches_the_template():
    org = services.create_organization("Catalog", "catalog", by="test")

    template, cloned = catalog(TEMPLATE_SCHEMA), catalog(org.schema_name)

    assert cloned == template
    names = {name for _, name, *_ in cloned["constraints"]}
    assert {
        "uq_alert_incident_kind",
        "uq_team_member",
        "ck_team_name_trimmed",
        "ck_team_member_role",
        "uq_api_key_prefix",
        "uq_api_key_hash",
        "ck_api_key_role",
        API_KEY_TEAM_FOREIGN_KEY,
        "ck_audit_event_actor_role",
        "ck_audit_event_team_role",
        "ck_audit_event_changes_object",
    } <= names
    indexes = {name for _, name, _ in cloned["indexes"]}
    assert {
        "uq_team_name",
        "uq_monitor_name",
        "monitors_team_id_idx",
        "audit_events_at_id_idx",
        "audit_events_actor_at_idx",
        "audit_events_subject_at_idx",
        "audit_events_target_at_idx",
    } <= indexes
    triggers = {name for _, name, _ in cloned["triggers"]}
    assert {"monitor_team_created", "monitor_team_changed"} <= triggers


def test_the_clone_itself_keeps_the_templates_names(monkeypatch):
    """Without the guard, so a django-tenants release that renames constraints on
    clone again (as before 4.1) fails here instead of being repaired unseen."""
    monkeypatch.setattr(template, "restore_constraint_names", lambda schema: 0)

    org = services.create_organization("Unguarded", "unguarded", by="test")

    assert catalog(org.schema_name) == catalog(TEMPLATE_SCHEMA)


def test_constraint_names_are_restored_after_the_clone():
    """The guard for a clone that renames a constraint again (django-tenants before
    4.1 did): a second alert of one kind would be a 500 in every new organization."""
    org = services.create_organization("Renamed", "renamed", by="test")

    assert restore_constraint_names(org.schema_name) == 0, "already done"
    with connection.cursor() as cursor:
        cursor.execute(
            f"ALTER TABLE {org.schema_name}.alerts"
            " RENAME CONSTRAINT uq_alert_incident_kind TO x"
        )
    assert restore_constraint_names(org.schema_name) == 1
