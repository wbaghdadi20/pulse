"""monitors 0045 on two organizations and the template: days stored before it get the
default line, and it undoes and applies again (docs/adr/0065, part 4)."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from monitors.models import CheckDay
from orgs.template import TEMPLATE_SCHEMA, _compose, template_is_current

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0044_check_hours_waiting")
HAS_LINE = """
SELECT count(*) FROM information_schema.columns
WHERE table_schema = %s AND table_name = 'check_days'
  AND column_name = 'coverage_line'
"""
A_DAY = """
INSERT INTO {}.check_days (
    monitor_id, day, checks, failures, degraded, maintenance_checks,
    maintenance_failures, maintenance_degraded, eligible_ms, maintenance_ms,
    judged_ms, degraded_ms, down_ms, checks_due
)
VALUES (%s, '2026-11-10', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
"""


def query(statement: str, params: list[Any]) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return cursor.fetchall() if cursor.description else []


def migrate_back(schema: str) -> None:
    query("SET CONSTRAINTS ALL IMMEDIATE", [])
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def test_a_day_stored_before_gets_the_default_line_and_the_way_back_drops_it(
    acme, globex
):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    for schema in every:
        migrate_back(schema)
        assert query(HAS_LINE, [schema]) == [(0,)]
    query(_compose(A_DAY, acme.schema_name), [1])

    migrate()

    assert template_is_current()
    for schema in every:
        assert query(HAS_LINE, [schema]) == [(1,)]
    with globex:
        assert not CheckDay.objects.exists()
    with acme:
        assert CheckDay.objects.get().coverage_line == 90

    migrate_back(acme.schema_name)
    assert query(HAS_LINE, [acme.schema_name]) == [(0,)]
    migrate()
    with acme:
        assert CheckDay.objects.get().coverage_line == 90
