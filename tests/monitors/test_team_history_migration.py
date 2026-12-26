"""monitors 0030 on two organizations and the template, with live, soft-deleted and
team monitors: each monitor gets one open period in its current team from its
creation, the trigger records later moves, and all of it undoes."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0029_check_error_type_tls")
CREATED = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(
    schema: str, statement: str, params: list[Any] | None = None
) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")), params)
        return list(cursor.fetchall()) if cursor.description else []


HISTORY_OBJECTS = """
SELECT 'table', to_regclass(%(schema)s || '.monitor_team_periods')::text
UNION ALL
SELECT 'function', proname FROM pg_proc JOIN pg_namespace ns ON ns.oid = pronamespace
WHERE nspname = %(schema)s AND proname = 'monitor_team_history'
UNION ALL
SELECT 'trigger', tgname FROM pg_trigger
WHERE tgrelid = to_regclass(%(schema)s || '.monitors') AND NOT tgisinternal
  AND tgname LIKE 'monitor\\_team\\_%%'
ORDER BY 1, 2
"""


def history_objects(schema: str) -> list[tuple[Any, ...]]:
    """The table, the function and the triggers, by name, in that schema."""
    with connection.cursor() as cursor:
        cursor.execute(HISTORY_OBJECTS, {"schema": schema})
        return list(cursor.fetchall())


def fill_as_before(org: Organization) -> dict[str, int]:
    """A team, and three monitors written with the models as they were: one in the
    team, one at organization level, one soft-deleted in the team."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    monitor = old.get_model("monitors", "Monitor").objects
    fields = {"url": "http://target:8000/", "timeout_s": 5, "interval_s": 30}
    with org:
        team = old.get_model("teams", "Team").objects.create(name="ERP")
        ids = {
            "team": team.pk,
            "in_team": monitor.create(name="erp", team=team, **fields).pk,
            "no_team": monitor.create(name="shop", **fields).pk,
            "deleted": monitor.create(
                name="old",
                team=team,
                deleted_at=CREATED + timedelta(days=1),
                purge_after=CREATED + timedelta(days=8),
                **fields,
            ).pk,
        }
        monitor.update(created_at=CREATED)
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return ids


def periods(schema: str) -> list[tuple[Any, ...]]:
    return query(
        schema,
        "SELECT monitor_id, team_id, since, until FROM {}.monitor_team_periods"
        " ORDER BY monitor_id, since",
    )


@pytest.fixture
def organizations(acme, globex) -> dict[str, tuple[Organization, dict[str, int]]]:
    """acme, globex and the template back before the team history, each organization
    with its monitors."""
    filled = {}
    for org in (acme, globex):
        migrate_back(org.schema_name)
        filled[org.slug] = (org, fill_as_before(org))
    migrate_back(TEMPLATE_SCHEMA)
    return filled


def test_each_monitor_starts_in_its_current_team_from_its_creation(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org, ids in organizations.values():
        assert periods(org.schema_name) == [
            (ids["in_team"], ids["team"], CREATED, None),
            (ids["no_team"], None, CREATED, None),
            (ids["deleted"], ids["team"], CREATED, None),
        ]
    assert periods(TEMPLATE_SCHEMA) == []
    assert template.template_is_current()


def test_a_move_after_the_migration_is_recorded(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    org, ids = organizations["globex"]

    query(
        org.schema_name,
        "UPDATE {}.monitors SET team_id = NULL WHERE id = %s",
        [ids["in_team"]],
    )

    moved = [p for p in periods(org.schema_name) if p[0] == ids["in_team"]]
    assert [(team, until is None) for _, team, _, until in moved] == [
        (ids["team"], False),
        (None, True),
    ]


def test_it_undoes_and_applies_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    every = [TEMPLATE_SCHEMA, *(org.schema_name for org, _ in organizations.values())]
    applied = {schema: history_objects(schema) for schema in every}
    for schema in every:
        assert applied[schema] == [
            ("function", "monitor_team_history"),
            ("table", f"{schema}.monitor_team_periods"),
            ("trigger", "monitor_team_changed"),
            ("trigger", "monitor_team_created"),
        ]

    for schema in every:
        migrate_back(schema)
        assert history_objects(schema) == [("table", None)]

    call_command("migrate_all", "--no-input", verbosity=0)

    for org, _ in organizations.values():
        assert history_objects(org.schema_name) == applied[org.schema_name]
        assert len(periods(org.schema_name)) == 3
