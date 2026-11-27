"""make migrate: public, the template, then every organization, stopping at the
first schema that fails and naming it (TEN-5)."""

import io
import re
import threading
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django_tenants.signals import schema_pre_migration

from orgs import services
from orgs.services import _compose
from tests.conftest import organization_row

# As manage.py does.
pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

ROOT = Path(__file__).resolve().parent.parent.parent


def test_migrating_stops_at_the_organization_that_fails_and_names_it(acme, globex):
    # Rows whose schemas are gone: migrating the first fails.
    broken = organization_row("Broken", "broken")
    after = organization_row("After", "after")
    started: list[str] = []

    def note(schema_name: str, **kwargs: object) -> None:
        started.append(schema_name)

    schema_pre_migration.connect(note, weak=False)
    try:
        with pytest.raises(CommandError) as failed:
            call_command("migrate_all", "--no-input", verbosity=0)
    finally:
        schema_pre_migration.disconnect(note)

    assert str(failed.value).startswith(
        f"Migrating {broken.schema_name}, broken ({broken.public_id}), failed;"
    )
    assert started[:2] == ["public", services.TEMPLATE_SCHEMA]
    assert acme.schema_name in started and globex.schema_name in started
    assert started[-1] == broken.schema_name
    assert after.schema_name not in started


def test_each_organization_is_printed_with_its_slug_and_public_id(acme, globex):
    """Schemas are named after ids: the lines say whose they are."""
    out = io.StringIO()

    call_command("migrate_all", "--no-input", verbosity=1, stdout=out)

    lines = out.getvalue().splitlines()
    for org in (acme, globex):
        assert f"{org.schema_name}: {org.slug} ({org.public_id})" in lines


def last_monitors_migration(schema: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            _compose(
                "SELECT max(name) FROM {}.django_migrations WHERE app = 'monitors'",
                schema,
            )
        )
        (name,) = cursor.fetchone()
    return str(name)


def has_column(schema: str, table: str, column: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = %s AND column_name = %s)",
            [schema, table, column],
        )
        (exists,) = cursor.fetchone()
    return bool(exists)


def test_every_organization_behind_the_code_is_migrated(acme, globex):
    """Both organizations from before the assignee (0014): migrate_all applies it, and
    whatever came after it, in each."""
    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    schemas = [acme.schema_name, globex.schema_name]
    for schema in schemas:
        call_command(
            "migrate_schemas",
            "monitors",
            "0013_monitor_timeout_below_interval",
            schema_name=schema,
            verbosity=0,
        )
    assert {last_monitors_migration(schema) for schema in schemas} == {
        "0013_monitor_timeout_below_interval"
    }
    assert not any(has_column(schema, "monitors", "assignee_id") for schema in schemas)

    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in schemas:
        assert last_monitors_migration(schema) == newest[1]
        assert has_column(schema, "monitors", "assignee_id")


def test_make_migrate_runs_this_command():
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(r"^migrate:.*\n\t.*manage\.py migrate_all$", makefile, re.M)


def test_migrating_the_template_holds_its_lock_the_whole_time(monkeypatch):
    """While it is held, a clone waits: tests/orgs/test_organizations.py."""
    inside, finish = threading.Event(), threading.Event()

    def migrating(*args, **kwargs):
        inside.set()
        finish.wait(10)

    monkeypatch.setattr(services, "call_command", migrating)

    def run() -> None:
        try:
            services.migrate_template()
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert inside.wait(5)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                " AND objid = %s AND mode = 'ExclusiveLock' AND granted"
                " AND pid <> pg_backend_pid()"
                # pg_locks is the whole server's: other xdist workers' databases too.
                " AND database = (SELECT oid FROM pg_database"
                " WHERE datname = current_database())",
                [services.TEMPLATE_LOCK],
            )
            (held,) = cursor.fetchone()
    finally:
        finish.set()
        thread.join(10)

    assert held == 1


def test_a_database_from_before_organizations_is_refused_before_anything_runs(
    monkeypatch,
):
    """v0.1.0's monitors are in public: migrating would leave them, and every account,
    with no organization, and exit 0."""
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE public.monitors (id bigint PRIMARY KEY)")
    ran: list[str] = []
    monkeypatch.setattr(
        "orgs.management.commands.migrate_all.call_command",
        lambda name, **kwargs: ran.append(name),
    )

    with pytest.raises(CommandError) as refused:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert "from before organizations" in str(refused.value)
    assert "README, Releases" in str(refused.value)
    assert ran == []


def test_a_database_with_organizations_has_no_monitors_table_in_public(acme):
    assert not services.has_tables_from_before_organizations()
