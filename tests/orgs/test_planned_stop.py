"""A migration that cannot work with the previous release is registered in
migrate_all.PLANNED_STOPS: the preflight names it, and migrate_all runs it only
with nothing else connected (docs/adr/0041)."""

import io

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from orgs import preflight
from orgs.management.commands import migrate_all
from orgs.preflight import Check, PlannedStop
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

REASON = "rewrites checks: every process stopped"
NOT_WRITTEN = ("monitors", "9999_not_written")
STOP = PlannedStop(NOT_WRITTEN, REASON)
APPLIED = PlannedStop(("monitors", "0001_initial"), REASON)


def forget(schema: str, migration: tuple[str, str]) -> None:
    """The schema's record of the migration, gone until the test's transaction ends."""
    with connection.cursor() as cursor:
        cursor.execute(
            _compose(
                "DELETE FROM {}.django_migrations WHERE app = %s AND name = %s", schema
            ),
            list(migration),
        )


@pytest.fixture
def stopped(monkeypatch) -> list[str]:
    """The planned stop registered, and nothing else connected."""
    monkeypatch.setattr(migrate_all, "PLANNED_STOPS", (STOP,))
    monkeypatch.setattr(migrate_all, "other_sessions", lambda: [])
    return []


def test_nothing_is_due_once_every_schema_has_the_migration():
    assert preflight.due([APPLIED]) == []


def test_a_stop_is_due_while_one_organization_lacks_it(globex):
    forget(globex.schema_name, APPLIED.migration)

    assert preflight.due([APPLIED]) == [APPLIED]


def test_a_stop_is_due_while_the_template_lacks_it():
    forget(TEMPLATE_SCHEMA, APPLIED.migration)

    assert preflight.due([APPLIED]) == [APPLIED]


def test_a_shared_apps_stop_is_due_while_public_lacks_it():
    stop = PlannedStop(("orgs", "0001_initial"), REASON)
    assert preflight.due([stop]) == []

    forget("public", stop.migration)

    assert preflight.due([stop]) == [stop]


def test_a_stop_is_not_due_where_the_app_has_no_tables(monkeypatch):
    """A fresh database: no schema has a record of the app."""
    monkeypatch.setattr(preflight, "_applied_migrations", lambda schema: set())

    assert preflight.due([STOP]) == []


def test_the_preflight_names_the_planned_stop_and_fails(stopped, schemas_migrated):
    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight")

    assert str(error.value).splitlines() == [
        "migrate_all would migrate nothing: this version needs a planned stop "
        "(README, Releases, A planned stop):",
        f"  monitors.9999_not_written: {REASON}",
    ]
    assert schemas_migrated == []


def test_migrate_all_refuses_while_another_session_is_connected_and_moves_nothing(
    stopped, monkeypatch, schemas_migrated
):
    monkeypatch.setattr(
        migrate_all,
        "other_sessions",
        lambda: ["api from 10.0.0.5", "a client from 10.0.0.6"],
    )

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert str(error.value).splitlines() == [
        "migrate_all changed nothing: this version needs a planned stop (README, "
        "Releases, A planned stop), and api from 10.0.0.5, a client from 10.0.0.6 "
        "connected to this database. Stop api, worker, deliveries, scheduler and beat first:",
        f"  monitors.9999_not_written: {REASON}",
    ]
    assert schemas_migrated == []


def test_migrate_all_runs_a_planned_stop_once_alone(stopped, schemas_migrated):
    out = io.StringIO()

    call_command("migrate_all", "--no-input", verbosity=0, stdout=out)

    assert out.getvalue() == f"Planned stop: monitors.9999_not_written: {REASON}\n"
    assert "public" in schemas_migrated


def test_migrate_all_asks_for_no_stop_when_none_is_due(monkeypatch, schemas_migrated):
    monkeypatch.setattr(migrate_all, "PLANNED_STOPS", (APPLIED,))
    monkeypatch.setattr(migrate_all, "other_sessions", lambda: ["api from 10.0.0.5"])

    call_command("migrate_all", "--no-input", verbosity=0)

    assert "public" in schemas_migrated


def test_refusals_are_reported_before_a_planned_stop(stopped, monkeypatch):
    monkeypatch.setattr(
        migrate_all,
        "PREFLIGHT_CHECKS",
        [Check(NOT_WRITTEN, "refused", lambda cursor: [7])],
    )

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight")

    assert "this version refuses 2 monitors" in str(error.value)
    assert "planned stop" not in str(error.value)


def test_every_planned_stop_names_a_migration_of_this_code():
    from django.db.migrations.loader import MigrationLoader

    on_disk = MigrationLoader(None, ignore_no_migrations=True).graph.nodes
    for stop in migrate_all.PLANNED_STOPS:
        assert stop.migration in on_disk, stop
