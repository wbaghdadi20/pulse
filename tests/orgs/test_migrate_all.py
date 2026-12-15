"""make migrate: public, the template, then every organization, stopping at the
first schema that fails and naming it."""

import io
import logging
import re
import threading
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django_tenants.signals import schema_pre_migration

from orgs import releases, services, template
from orgs.template import _compose
from tests.conftest import mark_deleted, mark_past_grace, organization_row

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
    assert started[:2] == ["public", template.TEMPLATE_SCHEMA]
    assert acme.schema_name in started and globex.schema_name in started
    # Refused before anything ran in it: nothing is created in public in its place.
    assert broken.schema_name not in started
    assert after.schema_name not in started
    assert not services.has_tables_from_before_organizations()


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
    """Both organizations from before the assignee (0014), later the contact:
    migrate_all applies it, and whatever came after it, in each."""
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
        assert has_column(schema, "monitors", "contact_id")
        assert has_column(schema, "monitors", "team_id")


def newest_monitors_migration() -> str:
    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    return str(newest[1])


def behind(schema: str) -> None:
    call_command(
        "migrate_schemas",
        "monitors",
        "0013_monitor_timeout_below_interval",
        schema_name=schema,
        verbosity=0,
    )


# Deleted organizations (docs/adr/0061): migrated while they can be restored; the
# purge drops a schema and leaves the row, which is then skipped.


def test_a_deleted_organization_is_migrated_and_named(acme, globex):
    behind(globex.schema_name)
    mark_deleted(globex)
    out = io.StringIO()

    call_command("migrate_all", "--no-input", verbosity=1, stdout=out)

    assert last_monitors_migration(globex.schema_name) == newest_monitors_migration()
    assert f"{globex.schema_name}: globex ({globex.public_id})" in (
        out.getvalue().splitlines()
    )


def test_a_deleted_organization_whose_schema_is_gone_is_skipped(acme, caplog):
    gone = mark_past_grace(organization_row("Gone", "gone"))
    after = services.create_organization("After", "after", by="test")
    behind(after.schema_name)
    out = io.StringIO()

    with caplog.at_level(logging.WARNING, logger="orgs"):
        call_command("migrate_all", "--no-input", verbosity=1, stdout=out)

    assert last_monitors_migration(after.schema_name) == newest_monitors_migration()
    assert not services.has_tables_from_before_organizations()
    assert releases.recorded(gone.schema_name) is None
    (line,) = [
        r
        for r in caplog.records
        if r.getMessage().startswith("schema_missing_not_migrated")
    ]
    assert line.levelname == "WARNING"
    assert (line.__dict__["organization"], line.__dict__["organization_id"]) == (
        "gone",
        str(gone.public_id),
    )
    assert (
        f"{gone.schema_name}: gone ({gone.public_id}) not migrated: deleted, and its "
        "schema no longer exists"
    ) in out.getvalue().splitlines()


def test_a_deleted_organization_whose_schema_is_gone_in_its_grace_period_stops_it(
    acme,
):
    """Its owner may still restore it: a schema lost before the purge was due is a
    fault, not a purge."""
    lost = mark_deleted(organization_row("Lost", "lost"))
    out = io.StringIO()

    with pytest.raises(CommandError, match=f"{lost.schema_name}, lost"):
        call_command("migrate_all", "--no-input", verbosity=0)
    with pytest.raises(CommandError, match="1 of them"):
        call_command("schema_releases", stdout=out)

    assert (
        f"{lost.schema_name} (lost): -, migrating: its last migration did not finish"
        in (out.getvalue().splitlines())
    )


def test_the_release_check_names_a_purged_organization_and_passes(acme):
    """make releases after such a run: the skipped organization is no failure, and
    no run can record it."""
    gone = mark_past_grace(organization_row("Gone", "gone"))
    call_command("migrate_all", "--no-input", verbosity=0)
    out = io.StringIO()

    call_command("schema_releases", stdout=out)

    lines = out.getvalue().splitlines()
    assert f"{gone.schema_name} (gone): deleted, its schema gone: skipped" in lines
    assert not any("never recorded" in line for line in lines)
    assert releases.skipped() is None


def test_make_migrate_runs_this_command():
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(r"^migrate:.*\n\t.*manage\.py migrate_all$", makefile, re.M)


def test_migrating_the_template_holds_its_lock_the_whole_time(monkeypatch):
    """While it is held, a clone waits: tests/orgs/test_organizations.py."""
    inside, finish = threading.Event(), threading.Event()

    def migrating(*args, **kwargs):
        inside.set()
        finish.wait(10)

    monkeypatch.setattr(template, "call_command", migrating)

    def run() -> None:
        try:
            template.migrate_template()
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
                [template.TEMPLATE_LOCK],
            )
            (held,) = cursor.fetchone()
    finally:
        finish.set()
        thread.join(10)

    assert held == 1


def test_a_database_from_before_organizations_is_refused_before_anything_runs(
    monkeypatch,
):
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
    assert "README, Releases, First install" in str(refused.value)
    assert ran == []


def test_a_database_with_organizations_has_no_monitors_table_in_public(acme):
    assert not services.has_tables_from_before_organizations()
