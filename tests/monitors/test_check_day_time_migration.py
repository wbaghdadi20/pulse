"""monitors 0042 on two organizations and the template: days stored by the hour become
days by time, and all of it undoes and applies again (docs/adr/0065, part 2)."""

from datetime import date
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from monitors.models import CheckDay
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose, template_is_current

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0041_check_hour_time")
HOUR_MS = 3_600_000
HOURS = ["hours_counted", "hours_covered", "hours_maintenance"]

COLUMNS = """
SELECT array_agg(column_name::text ORDER BY column_name)
FROM information_schema.columns
WHERE table_schema = %s AND table_name = 'check_days'
  AND (column_name LIKE 'hours\\_%%' OR column_name LIKE '%%\\_ms')
"""


def query(schema: str, statement: str, *params: Any) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, schema), params)
        return cursor.fetchall() if cursor.description else []


def columns(schema: str) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(COLUMNS, [schema])
        ((found,),) = cursor.fetchall()
    return list(found)


def migrate_back(schema: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def day_by_the_hour(org: Organization, monitor_id: int, **row: int) -> None:
    row = {
        "monitor_id": monitor_id, "checks": 0, "failures": 0, "degraded": 0,
        "maintenance_checks": 0, "maintenance_failures": 0, "maintenance_degraded": 0,
        "invalid_checks": 0, **row,
    }  # fmt: skip
    query(
        org.schema_name,
        f"INSERT INTO {{}}.check_days (day, {', '.join(row)})"
        f" VALUES ('2026-11-10'{', %s' * len(row)})",
        *row.values(),
    )


def hours_of(org: Organization) -> list[tuple[Any, ...]]:
    return query(
        org.schema_name,
        f"SELECT {', '.join(HOURS)} FROM {{}}.check_days ORDER BY monitor_id",
    )


def test_days_by_the_hour_become_days_by_time_and_back(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    by_time = ["degraded_ms", "down_ms", "eligible_ms", "judged_ms", "maintenance_ms"]
    for schema in every:
        assert columns(schema) == by_time
        migrate_back(schema)
        assert columns(schema) == HOURS
    day_by_the_hour(
        acme, 1, checks=1320, failures=132, degraded=66, maintenance_checks=120,
        maintenance_failures=12, maintenance_degraded=6, invalid_checks=30,
        hours_counted=22, hours_maintenance=2, hours_covered=20,
    )  # fmt: skip
    day_by_the_hour(acme, 2, hours_counted=24, hours_maintenance=0, hours_covered=0)

    migrate()

    assert template_is_current()
    for schema in every:
        assert columns(schema) == by_time
    with globex:
        assert not CheckDay.objects.exists()
    with acme:
        busy, silent = CheckDay.objects.order_by("monitor_id")
        assert busy.day == date(2026, 11, 10)
        assert (busy.eligible_ms, busy.maintenance_ms) == (22 * HOUR_MS, 2 * HOUR_MS)
        assert (busy.judged_ms, busy.down_ms) == (20 * HOUR_MS, 2 * HOUR_MS)
        assert (busy.degraded_ms, busy.checks_due) == (HOUR_MS, 1350)
        assert (silent.eligible_ms, silent.judged_ms) == (24 * HOUR_MS, 0)
        assert busy.time_estimated and silent.time_estimated

    for schema in every:
        migrate_back(schema)
    assert hours_of(acme) == [(22, 20, 2), (24, 0, 0)]
    assert hours_of(globex) == []
    migrate()
    with acme:
        assert CheckDay.objects.get(monitor_id=1).down_ms == 2 * HOUR_MS
