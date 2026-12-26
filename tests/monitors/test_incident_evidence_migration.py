"""monitors 0040 on a database with an open and an ended incident in two organizations
and the template: what an incident opened on is unknown for each, the previous
release's INSERT works on the new schema, and it undoes."""

from datetime import timedelta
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

BEFORE = ("monitors", "0039_monitor_target_versions")
ADDED = {
    "pattern",
    "recovery_passes",
    "first_failed_at",
    "error_type",
    "status_code",
    "fail_threshold",
    "interval_s",
}


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall()) if cursor.description else []


def columns(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'incidents'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def fill_as_before(org: Organization) -> None:
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    now = timezone.now()
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name="shop", url="http://target:8000/", timeout_s=5, interval_s=30
        )
        for cause, resolved_at in (
            ("ended", now - timedelta(hours=1)),
            ("open", None),
        ):
            old.get_model("monitors", "Incident").objects.create(
                monitor=monitor,
                cause=cause,
                opened_at=now - timedelta(hours=3),
                resolved_at=resolved_at,
            )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def known(schema: str) -> list[tuple[Any, ...]]:
    return query(
        schema,
        "SELECT cause, pattern, recovery_passes, first_failed_at, error_type,"
        " status_code, fail_threshold, interval_s FROM {}.incidents ORDER BY cause",
    )


NOTHING_KNOWN = (None,) * 7
EXPECTED = [("ended", *NOTHING_KNOWN), ("open", *NOTHING_KNOWN)]


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
        fill_as_before(org)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_what_a_stored_incident_opened_on_is_unknown(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert known(org.schema_name) == EXPECTED
    assert template.template_is_current()
    assert columns(TEMPLATE_SCHEMA) >= ADDED


def test_the_previous_release_still_opens_an_incident(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    acme = organizations[0]

    query(
        acme.schema_name,
        "INSERT INTO {}.incidents (monitor_id, kind, opened_at, cause)"
        " SELECT id, 'latency', now(), 'v0.2.0' FROM {}.monitors",
    )

    assert known(acme.schema_name) == [*EXPECTED, ("v0.2.0", *NOTHING_KNOWN)]


def test_it_undoes_and_applies_again(organizations):
    schemas = [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in schemas:
        migrate_back(schema)

    for schema in schemas:
        assert not columns(schema) & ADDED, schema

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    for org in organizations:
        assert known(org.schema_name) == EXPECTED
