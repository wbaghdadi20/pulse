"""monitors 0022 on a database with hours in two organizations and the template:
every hour rolled up before keeps its counts and gets {} for its codes, causes and
correct answers' latencies, and it all undoes."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose
from tests.conftest import create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0021_monitor_public_since")
NEW_COLUMNS = {"passing_latency_buckets", "status_counts", "error_counts"}


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall())


def columns(schema: str) -> dict[str, tuple[str | None, str]]:
    """check_hours' columns: their default and whether they take null."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, column_default, is_nullable"
            " FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'check_hours'",
            [schema],
        )
        return {name: (default, nullable) for name, default, nullable in cursor}


def fill_as_before(org: Organization) -> None:
    """A monitor with one hour, written with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name="erp-login", url="http://target:8000/", timeout_s=5, interval_s=30
        )
        old.get_model("monitors", "CheckHour").objects.create(
            monitor=monitor,
            hour="2026-12-01T10:00:00Z",
            checks=120,
            failures=7,
            degraded=2,
            latency_buckets={"16": 120},
        )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
        fill_as_before(org)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_every_hour_keeps_its_counts_and_gets_empty_codes_and_causes(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert query(
            org.schema_name,
            "SELECT checks, failures, degraded, latency_buckets,"
            " passing_latency_buckets, status_counts, error_counts"
            " FROM {}.check_hours",
        ) == [(120, 7, 2, '{"16": 120}', "{}", "{}", "{}")]


def test_the_columns_take_no_null_and_default_to_empty_everywhere(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        added = {
            name: shape
            for name, shape in columns(schema).items()
            if name in NEW_COLUMNS
        }
        assert added == dict.fromkeys(NEW_COLUMNS, ("'{}'::jsonb", "NO")), schema
    assert template.template_is_current()


def test_it_undoes_and_applies_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    schemas = [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]

    for schema in schemas:
        migrate_back(schema)

    for schema in schemas:
        assert NEW_COLUMNS.isdisjoint(columns(schema)), schema
    assert query(
        organizations[0].schema_name, "SELECT checks, failures FROM {}.check_hours"
    ) == [(120, 7)]
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    for org in organizations:
        assert NEW_COLUMNS <= set(columns(org.schema_name))


def test_after_going_back_by_the_template_only_older_hours_get_empty_counts(acme):
    """The README's way back: 0022 unapplied from the template only. The older
    code's roll-up names the old columns, so its hours get {}."""
    call_command("migrate_all", "--no-input", verbosity=0)
    migrate_back(TEMPLATE_SCHEMA)
    assert not template.template_is_current()
    with acme:
        create_monitor()
    query(
        acme.schema_name,
        "INSERT INTO {}.check_hours (monitor_id, hour, checks, failures, latency_buckets)"
        " SELECT id, '2026-12-01T11:00:00Z', 60, 0, jsonb_build_object('16', 60)"
        " FROM {}.monitors RETURNING id",
    )

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    assert query(
        acme.schema_name,
        "SELECT passing_latency_buckets, status_counts, error_counts"
        " FROM {}.check_hours",
    ) == [("{}", "{}", "{}")]
