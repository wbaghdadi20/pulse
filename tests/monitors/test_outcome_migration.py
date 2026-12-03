"""monitors 0018 to 0020 on a database with checks, hours and maintenance windows in
two organizations and the template: each check's outcome comes from ok, nothing
counts as run during maintenance, an open window starts at the migration, the
covering index is swapped, and all of it undoes."""

from datetime import timedelta
from importlib import import_module
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0017_no_credentials_in_urls")
OLD_INDEX = "checks_monitor_checked_cover"
NEW_INDEX = "checks_monitor_checked_outcome"


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall())


def indexes(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname FROM pg_indexes"
            " WHERE schemaname = %s AND tablename = 'checks'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def columns(schema: str, table: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = %s",
            [schema, table],
        )
        return {name for (name,) in cursor.fetchall()}


def fill_as_before(org: Organization) -> None:
    """Three monitors (in a window, after one, never in one), each with a passing
    and a failing check and an hour: written with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    now = timezone.now()
    windows = {
        "open": now + timedelta(hours=1),
        "ended": now - timedelta(hours=1),
        "never": None,
    }
    with org:
        for name, until in windows.items():
            monitor = old.get_model("monitors", "Monitor").objects.create(
                name=name,
                url="http://target:8000/",
                timeout_s=5,
                interval_s=30,
                maintenance_until=until,
            )
            for ok, status_code in ((True, 200), (False, 503)):
                old.get_model("monitors", "Check").objects.create(
                    monitor=monitor, ok=ok, status_code=status_code, latency_ms=10
                )
            old.get_model("monitors", "CheckHour").objects.create(
                monitor=monitor,
                hour="2026-12-01T10:00:00Z",
                checks=120,
                failures=7,
                latency_buckets={"16": 120},
            )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    """acme, globex and the template back before outcomes, each organization with
    its monitors, checks and hours."""
    for org in (acme, globex):
        migrate_back(org.schema_name)
        fill_as_before(org)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_each_check_gets_the_outcome_its_ok_said_and_no_maintenance(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert sorted(
            query(
                org.schema_name,
                "SELECT m.name, c.status_code, c.outcome, c.during_maintenance"
                " FROM {}.checks c JOIN {}.monitors m ON m.id = c.monitor_id",
            )
        ) == [
            ("ended", 200, "up", False),
            ("ended", 503, "down", False),
            ("never", 200, "up", False),
            ("never", 503, "down", False),
            ("open", 200, "up", False),
            ("open", 503, "down", False),
        ]
        assert "ok" not in columns(org.schema_name, "checks")


def test_every_hour_keeps_its_failures_and_counts_nothing_new(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert query(
            org.schema_name,
            "SELECT DISTINCT checks, failures, degraded, maintenance_checks,"
            " maintenance_failures, maintenance_degraded FROM {}.check_hours",
        ) == [(120, 7, 0, 0, 0, 0)]


def test_only_a_window_open_now_gets_a_start_the_migrations_time(organizations):
    before = timezone.now()

    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        starts = dict(
            query(
                org.schema_name, "SELECT name, maintenance_started_at FROM {}.monitors"
            )
        )
        assert (starts["ended"], starts["never"]) == (None, None)
        assert before - timedelta(minutes=1) < starts["open"] <= timezone.now()


def test_the_covering_index_is_swapped_everywhere(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        assert NEW_INDEX in indexes(schema), schema
        assert OLD_INDEX not in indexes(schema), schema
    assert template.template_is_current()


def test_the_swap_runs_outside_a_transaction():
    """CONCURRENTLY needs it: inside one, Postgres refuses, and the operations fall
    back to a build that blocks inserts (core/migration_operations.py)."""
    swap = import_module("monitors.migrations.0019_checks_outcome_covering_index")

    assert swap.Migration.atomic is False


def test_all_three_undo_and_apply_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    acme = organizations[0]
    # Saved by the new code: an outcome and no ok.
    query(
        acme.schema_name,
        "INSERT INTO {}.checks (monitor_id, checked_at, outcome, latency_ms)"
        " SELECT id, now(), outcome, 10 FROM {}.monitors,"
        " (VALUES ('degraded'), ('down')) AS saved (outcome)"
        " WHERE name = 'never' RETURNING id",
    )
    # The template first, as the README's steps go back.
    schemas = [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]

    for schema in schemas:
        migrate_back(schema)

    assert query(
        acme.schema_name,
        "SELECT status_code, ok FROM {}.checks c JOIN {}.monitors m"
        " ON m.id = c.monitor_id WHERE m.name = 'never' ORDER BY c.id",
    ) == [(200, True), (503, False), (None, True), (None, False)]
    for schema in schemas:
        assert OLD_INDEX in indexes(schema), schema
        assert NEW_INDEX not in indexes(schema), schema
        assert {"outcome", "during_maintenance"}.isdisjoint(columns(schema, "checks"))
        assert "maintenance_started_at" not in columns(schema, "monitors")
        assert "degraded" not in columns(schema, "check_hours")
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    for org in organizations:
        assert NEW_INDEX in indexes(org.schema_name)


def test_back_from_before_ok_is_dropped_each_check_keeps_or_gets_its_ok(
    organizations,
):
    """Stopped after 0018 and 0019, where ok is still there: a check saved by the
    new code has none, and gets it from its outcome; the others keep theirs."""
    acme = organizations[0]
    call_command(
        "migrate_schemas",
        "monitors",
        "0019_checks_outcome_covering_index",
        schema_name=acme.schema_name,
        verbosity=0,
    )
    query(
        acme.schema_name,
        "INSERT INTO {}.checks (monitor_id, checked_at, outcome, latency_ms)"
        " SELECT id, now(), outcome, 10 FROM {}.monitors,"
        " (VALUES ('degraded'), ('down')) AS saved (outcome)"
        " WHERE name = 'never' RETURNING id",
    )

    migrate_back(acme.schema_name)

    assert query(
        acme.schema_name,
        "SELECT status_code, ok FROM {}.checks c JOIN {}.monitors m"
        " ON m.id = c.monitor_id WHERE m.name = 'never' ORDER BY c.id",
    ) == [(200, True), (503, False), (None, True), (None, False)]
