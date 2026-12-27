"""monitors 0046 on an organization with monitors and on the template: it applies, counts
from then on, undoes, and applies again (docs/adr/0072)."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from orgs.template import TEMPLATE_SCHEMA
from tests.monitors.test_interval_history_migration import migrate, query

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0045_coverage_line")
OBJECTS = """
SELECT to_regclass(%(schema)s || '.status_page_withdrawals') IS NOT NULL,
    (SELECT count(*) FROM pg_proc JOIN pg_namespace ns ON ns.oid = pronamespace
     WHERE nspname = %(schema)s AND proname = 'status_page_withdrawal'),
    (SELECT count(*) FROM pg_trigger
     WHERE tgrelid = to_regclass(%(schema)s || '.monitors')
       AND tgname IN ('monitor_withdrawn', 'public_monitor_removed'))
"""


def objects(schema: str) -> tuple[Any, ...]:
    """Whether the table is there, and how many of the function and the triggers."""
    with connection.cursor() as cursor:
        cursor.execute(OBJECTS, {"schema": schema})
        (found,) = cursor.fetchall()
        return tuple(found)


def make_private(schema: str) -> None:
    query(
        schema,
        "UPDATE {}.monitors SET is_public = false, public_since = NULL"
        " WHERE name = 'shop'",
    )
    query(schema, "SET CONSTRAINTS ALL IMMEDIATE")


def test_it_applies_undoes_and_applies_again(acme):
    schema = acme.schema_name
    for each in (schema, TEMPLATE_SCHEMA):
        assert objects(each) == (True, 1, 2)
        call_command("migrate_schemas", *BEFORE, schema_name=each, verbosity=0)
        assert objects(each) == (False, 0, 0)
    query(
        schema,
        "INSERT INTO {}.monitors (name, url, method, timeout_s, interval_s, is_public,"
        " public_since, created_at, next_check_at)"
        " VALUES ('shop', 'http://target:8000/', 'GET', 5, 60, true, now(), now(), now())",
    )
    query(schema, "SET CONSTRAINTS ALL IMMEDIATE")

    migrate()

    assert objects(schema) == objects(TEMPLATE_SCHEMA) == (True, 1, 2)
    assert query(schema, "SELECT total FROM {}.status_page_withdrawals") == []
    make_private(schema)
    assert query(schema, "SELECT total FROM {}.status_page_withdrawals") == [(1,)]
