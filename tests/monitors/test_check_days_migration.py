"""monitors 0033 in two organizations and the template: check_days comes with its
named constraint and index, the hourly job fills it, and it undoes and comes back."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from orgs.template import TEMPLATE_SCHEMA

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0032_check_outcome_allows_invalid")

TABLE = """
SELECT to_regclass(%(schema)s || '.check_days')::text,
       (SELECT array_agg(conname::text ORDER BY conname) FROM pg_constraint
        WHERE conrelid = to_regclass(%(schema)s || '.check_days') AND contype = 'u'),
       (SELECT array_agg(indexname::text ORDER BY indexname) FROM pg_indexes
        WHERE schemaname = %(schema)s AND tablename = 'check_days')
"""


def table(schema: str) -> tuple[Any, ...]:
    with connection.cursor() as cursor:
        cursor.execute(TABLE, {"schema": schema})
        row = cursor.fetchone()
    assert row is not None
    return tuple(row)


def test_it_applies_undoes_and_applies_again(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    for schema in every:
        assert table(schema) == (
            f"{schema}.check_days",
            ["uq_check_day"],
            ["check_days_day_idx", "check_days_pkey", "uq_check_day"],
        )

    for schema in every:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
        assert table(schema) == (None, None, None)

    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in every:
        assert table(schema)[0] == f"{schema}.check_days"
