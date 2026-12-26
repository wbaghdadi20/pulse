"""Audit entries, account events and operator events cannot be changed, and are deleted
only by core.retention: the database refuses the rest, whoever asks (docs/adr/0044)."""

from datetime import timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, models, transaction

from accounts.models import AccountEvent, User
from audit.actions import Action
from audit.models import AuditEvent
from audit.recording import SYSTEM, Target, record
from core import retention
from core.db import database_clock, delete_at_once, violated_constraint
from orgs.models import OperatorEvent
from orgs.services import create_organization
from orgs.template import TEMPLATE_SCHEMA
from orgs.tenancy import in_schema

TABLES = ("audit_events", "account_events", "operator_events")


@pytest.fixture
def events(acme) -> dict[str, models.Model]:
    """One row in each protected table."""
    alice = User.objects.create_user("alice@example.com")
    return {
        "audit_events": written(),
        "account_events": AccountEvent.objects.create(
            user=alice, action="mfa_enrolled", at=database_clock()
        ),
        "operator_events": OperatorEvent.objects.create(
            actor="Ops Carol", action="sessions.ended", changes={}
        ),
    }


def written() -> AuditEvent:
    with transaction.atomic():
        entry = record(SYSTEM, Action.MONITOR_PURGED, Target("monitor", 7))
    assert entry is not None
    return entry


def refused_by(work: Any) -> str | None:
    """The trigger that refused it."""
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        work()
    return violated_constraint(caught.value)


def execute(statement: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement)


@pytest.mark.parametrize("table", TABLES)
def test_a_row_cannot_be_changed(events, table):
    rows = type(events[table])._base_manager.filter(pk=events[table].pk)

    assert refused_by(lambda: rows.update(action="x")) == f"{table}_append_only"


@pytest.mark.parametrize("table", TABLES)
def test_a_row_cannot_be_deleted(events, table):
    rows = type(events[table])._base_manager.filter(pk=events[table].pk)

    assert refused_by(lambda: delete_at_once(rows)) == f"{table}_append_only"
    assert rows.exists()


@pytest.mark.parametrize("table", TABLES)
def test_a_table_cannot_be_emptied(events, table):
    # Postgres truncates no table whose foreign keys wait for the commit.
    execute("SET CONSTRAINTS ALL IMMEDIATE")

    assert refused_by(lambda: execute(f"TRUNCATE {table}")) == f"{table}_no_truncate"


@pytest.mark.parametrize("table", TABLES)
def test_not_even_retention_changes_a_row(events, table):
    rows = type(events[table])._base_manager.filter(pk=events[table].pk)

    def with_its_flag() -> None:
        retention._allow_deletes(retention.AUDIT_RETENTION)
        rows.update(action="x")

    assert refused_by(with_its_flag) == f"{table}_append_only"


def test_retention_deletes_what_is_past_its_period_and_nothing_newer(events, settings):
    settings.PULSE_AUDIT_RETENTION_DAYS = 100
    old = AuditEvent.objects.create(
        actor_email="system",
        actor_role="system",
        action="monitor.purged",
        target_type="monitor",
        changes={},
        at=database_clock() - timedelta(days=101),
    )

    assert retention.run()["audit_events"] == 1

    assert not AuditEvent.objects.filter(pk=old.pk).exists()
    assert AuditEvent.objects.filter(pk=events["audit_events"].pk).exists()


def test_the_permission_to_delete_ends_with_retentions_transaction(committed):
    """Without a test transaction, which would be the one that ends."""
    entry = written()
    retention.run()

    assert refused_by(entry.delete) == "audit_events_append_only"


def test_an_account_with_events_cannot_be_deleted_as_its_events_would_go(events):
    """Nothing in Pulse deletes one but restore-tenant-undo (backup/backup.py)."""
    alice = User.objects.filter(email="alice@example.com")

    assert refused_by(alice.delete) == "account_events_append_only"


@pytest.mark.django_db
@pytest.mark.starts_in_public
def test_a_new_organizations_entries_are_protected_too():
    org = create_organization("Initech", "initech", by="test")

    with org:
        written()
        assert refused_by(AuditEvent.objects.all().delete) == "audit_events_append_only"


def triggers(schema: str) -> set[tuple[str, str]]:
    """Each append-only trigger of this schema, with the schema of its function."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT t.tgname, f.pronamespace::regnamespace::text"
            " FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
            " JOIN pg_proc f ON f.oid = t.tgfoid"
            " WHERE c.relnamespace = %s::regnamespace AND NOT t.tgisinternal"
            " AND f.proname LIKE '%%append_only'",
            [schema],
        )
        return set(cursor.fetchall())


def in_every_schema(schemas: list[str]) -> dict[str, set[tuple[str, str]]]:
    return {schema: triggers(schema) for schema in ["public", *schemas]}


@pytest.mark.starts_in_public
def test_the_migrations_undo_and_apply_again(acme, globex):
    schemas = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    expected = {
        schema: {
            ("audit_events_append_only", schema),
            ("audit_events_no_truncate", schema),
        }
        for schema in schemas
    }
    expected["public"] = {
        (f"{table}_{what}", "public")
        for table in ("account_events", "operator_events")
        for what in ("append_only", "no_truncate")
    }
    assert in_every_schema(schemas) == expected

    for schema in schemas:
        call_command(
            "migrate_schemas",
            "audit",
            "0002_monitor_urls_shown",
            schema_name=schema,
            verbosity=0,
        )
    call_command(
        "migrate_schemas",
        "orgs",
        "0014_organization_purge",
        schema_name="public",
        verbosity=0,
    )
    assert set().union(*in_every_schema(schemas).values()) == set()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert in_every_schema(schemas) == expected
    with in_schema(acme.schema_name):
        assert refused_by(written().delete) == "audit_events_append_only"
