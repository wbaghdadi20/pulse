"""teams 0001 and monitors 0016 on a database with organizations and monitors, in
their schemas and in the template: every monitor stays in no team with its contact
(the assignee before) and its history, no team is created, and both undo."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from accounts.models import User
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose
from tests.conftest import membership_of

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0015_monitor_interval_at_most_day")
HISTORY = ("checks", "check_hours", "incidents", "alerts")


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
    call_command("migrate_schemas", "teams", "zero", schema_name=schema, verbosity=0)


def query(schema: str, statement: Any) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, schema))
        return list(cursor.fetchall())


def has_table(schema: str, table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{schema}.{table}"])
        return bool(cursor.fetchone() != (None,))


def history(schema: str) -> dict[str, int]:
    counts = {}
    for table in HISTORY:
        with connection.cursor() as cursor:
            cursor.execute(_compose("SELECT count(*) FROM {}.{}", schema, table))
            (counts[table],) = cursor.fetchone()
    return counts


def fill_as_before(org: Organization, assignee: int) -> None:
    """Two monitors, one assigned and one not, each with checks, an hour, an
    incident and its alert: written with the models as they were at BEFORE."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        for name, assignee_id in (("assigned", assignee), ("unassigned", None)):
            monitor = old.get_model("monitors", "Monitor").objects.create(
                name=name,
                url="http://target:8000/",
                timeout_s=5,
                interval_s=30,
                assignee_id=assignee_id,
            )
            for ok in (True, False, True):
                old.get_model("monitors", "Check").objects.create(
                    monitor=monitor, ok=ok, latency_ms=10
                )
            old.get_model("monitors", "CheckHour").objects.create(
                monitor=monitor,
                hour="2026-12-01T10:00:00Z",
                checks=120,
                failures=1,
                latency_buckets={"16": 120},
            )
            incident = old.get_model("monitors", "Incident").objects.create(
                monitor=monitor, cause="down"
            )
            old.get_model("monitors", "Alert").objects.create(
                incident=incident, kind="opened"
            )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


@pytest.fixture
def organizations(acme, globex) -> dict[Organization, int]:
    """acme and globex, and the template, back before teams, each organization with
    its monitors; the membership the assigned ones are assigned to."""
    assignees = {}
    for org in (acme, globex):
        migrate_back(org.schema_name)
        member = membership_of(User.objects.create_user(f"x@{org.slug}.example"), org)
        fill_as_before(org, member.pk)
        assignees[org] = member.pk
    migrate_back(TEMPLATE_SCHEMA)
    return assignees


def test_every_monitor_keeps_its_contact_and_history_in_no_team(organizations):
    before = {org: history(org.schema_name) for org in organizations}

    call_command("migrate_all", "--no-input", verbosity=0)

    for org, assignee in organizations.items():
        schema = org.schema_name
        assert sorted(
            query(schema, "SELECT name, contact_id, team_id FROM {}.monitors")
        ) == [("assigned", assignee, None), ("unassigned", None, None)]
        assert history(schema) == before[org]
        assert query(schema, "SELECT count(*) FROM {}.teams") == [(0,)]
        assert query(schema, "SELECT count(*) FROM {}.team_members") == [(0,)]
    assert has_table(TEMPLATE_SCHEMA, "teams")
    assert query(TEMPLATE_SCHEMA, "SELECT count(*) FROM {}.teams") == [(0,)]
    assert template.template_is_current()


def test_both_migrations_undo_and_apply_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    schemas = [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]

    for schema in schemas:
        migrate_back(schema)

    for org, assignee in organizations.items():
        assert sorted(
            query(org.schema_name, "SELECT name, assignee_id FROM {}.monitors")
        ) == [("assigned", assignee), ("unassigned", None)]
    for schema in schemas:
        assert not has_table(schema, "teams")
        assert not has_table(schema, "team_members")
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    for org, assignee in organizations.items():
        assert sorted(
            query(org.schema_name, "SELECT name, contact_id FROM {}.monitors")
        ) == [("assigned", assignee), ("unassigned", None)]


def test_the_contacts_index_has_the_name_django_gives_one_on_contact_id(
    organizations,
):
    call_command("migrate_all", "--no-input", verbosity=0)
    with connection.schema_editor() as editor:
        djangos = editor._create_index_name(  # type: ignore[attr-defined]
            "monitors", ["contact_id"], suffix=""
        )

    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = %s"
                " AND indexdef LIKE '%%(contact_id)'",
                [schema],
            )
            assert cursor.fetchall() == [(djangos,)], schema
