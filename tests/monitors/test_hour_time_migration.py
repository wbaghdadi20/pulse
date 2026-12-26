"""monitors 0041 on two organizations and the template: the hours' time columns come
empty, v0.2.0 goes on writing without them, the hourly job fills them, and all of it
undoes and applies again (docs/adr/0065, part 2)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from monitors import estimates
from monitors.models import CheckHour
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose, template_is_current

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0040_incident_evidence")
HOUR = datetime(2026, 11, 10, 11, tzinfo=UTC)
COLUMNS = ["degraded_ms", "down_ms", "judged_ms", "maintenance_ms"]

ADDED = """
SELECT (SELECT array_agg(column_name::text ORDER BY column_name)
        FROM information_schema.columns
        WHERE table_schema = %(schema)s AND table_name = 'check_hours'
          AND column_name LIKE '%%\\_ms' AND is_nullable = 'YES'),
       (SELECT convalidated FROM pg_constraint
        WHERE conrelid = to_regclass(%(schema)s || '.check_hours')
          AND conname = 'ck_check_hour_time')
"""


def added(schema: str) -> tuple[Any, ...]:
    with connection.cursor() as cursor:
        cursor.execute(ADDED, {"schema": schema})
        (row,) = cursor.fetchall()
    return tuple(row)


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def monitor_with_an_hour(org: Organization) -> int:
    """Written with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name="shop", url="http://target:8000/", timeout_s=5, interval_s=60
        )
        old.get_model("monitors", "Monitor").objects.update(
            created_at=datetime(2026, 11, 1, tzinfo=UTC)
        )
        # Pending foreign key checks stop Postgres from altering the tables.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    v0_2_0_writes(org, monitor.pk, HOUR)
    return int(monitor.pk)


def v0_2_0_writes(org: Organization, monitor_id: int, hour: datetime) -> None:
    """The columns v0.2.0's roll-up names, and its upsert of the same hour."""
    statement = (
        "INSERT INTO {}.check_hours (monitor_id, hour, checks, failures,"
        " latency_buckets) VALUES (%s, %s, 60, 6, '{{}}')"
        " ON CONFLICT (monitor_id, hour) DO UPDATE SET checks = EXCLUDED.checks"
    )
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, org.schema_name), [monitor_id, hour])
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def test_it_applies_undoes_and_applies_again_and_v0_2_0_writes_on_it(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    for schema in every:
        assert added(schema) == (COLUMNS, True)
        migrate_back(schema)
        assert added(schema) == (None, None)
    monitors = {org.slug: monitor_with_an_hour(org) for org in (acme, globex)}

    migrate()

    assert template_is_current()
    for schema in every:
        assert added(schema) == (COLUMNS, True)
    later = HOUR.replace(hour=12)
    v0_2_0_writes(acme, monitors["acme"], later)
    with acme:
        assert estimates.first_missing() == HOUR
        assert estimates.fill() == 2
        assert set(CheckHour.objects.values_list("hour", "judged_ms", "down_ms")) == {
            (HOUR, 3_600_000, 360_000),
            (later, 3_600_000, 360_000),
        }
    with globex:
        assert estimates.first_missing() == HOUR, "the other organization's own rows"

    v0_2_0_writes(acme, monitors["acme"], HOUR)
    with acme:
        assert CheckHour.objects.get(hour=HOUR).judged_ms == 3_600_000

    for schema in every:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        migrate_back(schema)
    migrate()
    with acme:
        assert estimates.first_missing() == HOUR
