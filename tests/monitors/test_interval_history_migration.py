"""monitors 0037 on two organizations and the template: a live monitor's history
starts at the migration, a deleted one's holds its interval and no time, writes after
it are recorded, and all of it undoes (docs/adr/0065, part 1)."""

from datetime import datetime, timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.db import database_clock
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0036_alert_notification")


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def query(schema: str, statement: str, *params: Any) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")), params)
        return list(cursor.fetchall()) if cursor.description else []


OBJECTS = """
SELECT 'table', to_regclass(%(schema)s || '.monitor_interval_periods')::text
UNION ALL
SELECT 'function', proname FROM pg_proc JOIN pg_namespace ns ON ns.oid = pronamespace
WHERE nspname = %(schema)s AND proname = 'monitor_interval_history'
UNION ALL
SELECT 'trigger', tgname FROM pg_trigger
WHERE tgrelid = to_regclass(%(schema)s || '.monitors') AND NOT tgisinternal
  AND tgname LIKE 'monitor\\_interval\\_%%'
ORDER BY 1, 2
"""


def objects(schema: str) -> list[tuple[Any, ...]]:
    """The table, the function and the triggers, by name, in that schema."""
    with connection.cursor() as cursor:
        cursor.execute(OBJECTS, {"schema": schema})
        return list(cursor.fetchall())


def periods(schema: str) -> list[tuple[Any, ...]]:
    return query(
        schema,
        "SELECT monitor_id, interval_s, since, until"
        " FROM {}.monitor_interval_periods ORDER BY monitor_id, since, id",
    )


def fill_as_before(org: Organization, deleted_at: datetime) -> dict[str, int]:
    """Two live monitors and a deleted one, written with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    monitor = old.get_model("monitors", "Monitor").objects
    fields = {"url": "http://target:8000/", "timeout_s": 5}
    with org:
        ids = {
            "minute": monitor.create(name="shop", interval_s=60, **fields).pk,
            "hour": monitor.create(name="erp", interval_s=3600, **fields).pk,
            "deleted": monitor.create(
                name="old",
                interval_s=300,
                deleted_at=deleted_at,
                purge_after=deleted_at + timedelta(days=30),
                **fields,
            ).pk,
        }
        monitor.update(created_at=deleted_at - timedelta(days=90))
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return ids


Filled = dict[str, tuple[Organization, dict[str, int]]]


@pytest.fixture
def deleted_at(db) -> datetime:
    return database_clock() - timedelta(days=2)


@pytest.fixture
def organizations(acme, globex, deleted_at) -> Filled:
    """acme, globex and the template before the history, each organization with its
    monitors."""
    filled = {}
    for org in (acme, globex):
        migrate_back(org.schema_name)
        filled[org.slug] = (org, fill_as_before(org, deleted_at))
    migrate_back(TEMPLATE_SCHEMA)
    return filled


def test_a_live_monitors_history_starts_at_the_migration_not_at_its_creation(
    organizations, deleted_at
):
    before = database_clock()

    migrate()

    after = database_clock()
    for org, ids in organizations.values():
        minute, hour, gone = periods(org.schema_name)
        assert (minute[:2], minute[3]) == ((ids["minute"], 60), None)
        assert (hour[:2], hour[3]) == ((ids["hour"], 3600), None)
        assert before <= minute[2] <= after
        assert before <= hour[2] <= after
        assert gone == (ids["deleted"], 300, deleted_at, deleted_at)
    assert periods(TEMPLATE_SCHEMA) == []
    assert template.template_is_current()


def test_what_v0_2_0_writes_on_the_new_schema_is_recorded(organizations):
    """v0.2.0 inserts, updates and deletes rows, and knows no deleted_at."""
    migrate()
    org, ids = organizations["globex"]
    schema = org.schema_name

    query(schema, "UPDATE {}.monitors SET interval_s = 30 WHERE id = %s", ids["minute"])
    query(schema, "DELETE FROM {}.monitors WHERE id = %s", ids["hour"])
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        new = old.get_model("monitors", "Monitor").objects.create(
            name="new", url="http://target:8000/", timeout_s=5, interval_s=600
        )

    found = [(pk, seconds, until is None) for pk, seconds, _, until in periods(schema)]
    assert found == [
        (ids["minute"], 60, False),
        (ids["minute"], 30, True),
        (ids["hour"], 3600, False),
        (ids["deleted"], 300, False),
        (new.pk, 600, True),
    ]


def test_it_undoes_and_applies_again(organizations):
    migrate()
    every = [TEMPLATE_SCHEMA, *(org.schema_name for org, _ in organizations.values())]
    applied = {schema: objects(schema) for schema in every}
    for schema in every:
        assert applied[schema] == [
            ("function", "monitor_interval_history"),
            ("table", f"{schema}.monitor_interval_periods"),
            ("trigger", "monitor_interval_changed"),
            ("trigger", "monitor_interval_created"),
            ("trigger", "monitor_interval_removed"),
        ]

    for schema in every:
        migrate_back(schema)
        assert objects(schema) == [("table", None)]
    for org, ids in organizations.values():
        query(
            org.schema_name,
            "UPDATE {}.monitors SET interval_s = 30 WHERE id = %s",
            ids["minute"],
        )

    migrate()

    for org, _ in organizations.values():
        assert objects(org.schema_name) == applied[org.schema_name]
        assert [seconds for _, seconds, _, _ in periods(org.schema_name)] == [
            30,
            3600,
            300,
        ]
