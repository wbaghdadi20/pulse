"""monitors 0025 and 0026 on a database with open and ended incidents in two
organizations and the template: every ended incident reads recovered, an open one
has no reason, the backfill runs in batches outside a transaction, and all of it
undoes."""

from datetime import timedelta
from importlib import import_module
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from monitors.models import Incident
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0024_degraded_latency_and_latency_incidents")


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
    """One monitor with an open incident and two ended ones, written with the
    models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    now = timezone.now()
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name="shop", url="http://target:8000/", timeout_s=5, interval_s=30
        )
        incident = old.get_model("monitors", "Incident")
        for cause, resolved_at in (
            ("open", None),
            ("ended", now - timedelta(hours=1)),
            ("slow", now - timedelta(hours=2)),
        ):
            incident.objects.create(
                monitor=monitor,
                cause=cause,
                opened_at=now - timedelta(hours=3),
                resolved_at=resolved_at,
            )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def reasons(schema: str) -> list[tuple[str, str | None]]:
    return query(schema, "SELECT cause, closed_reason FROM {}.incidents ORDER BY cause")


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    """acme, globex and the template back before closed_reason, each organization
    with its incidents."""
    for org in (acme, globex):
        migrate_back(org.schema_name)
        fill_as_before(org)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


EXPECTED = [("ended", "recovered"), ("open", None), ("slow", "recovered")]


def test_every_ended_incident_is_recovered_and_an_open_one_has_no_reason(
    organizations,
):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert reasons(org.schema_name) == EXPECTED
    assert template.template_is_current()


def test_the_backfill_works_in_batches(organizations, monkeypatch):
    backfill = import_module("monitors.migrations.0026_incident_closed_reason_backfill")
    monkeypatch.setattr(backfill, "BATCH", 1)

    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert reasons(org.schema_name) == EXPECTED


def test_the_backfill_runs_outside_a_transaction():
    """Each batch commits on its own: the previous release keeps writing incidents
    while it runs, and waits on one batch's rows at most."""
    backfill = import_module("monitors.migrations.0026_incident_closed_reason_backfill")

    assert backfill.Migration.atomic is False


def test_both_undo_and_apply_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    schemas = [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]

    for schema in schemas:
        migrate_back(schema)

    for schema in schemas:
        assert "closed_reason" not in columns(schema), schema
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    for org in organizations:
        assert reasons(org.schema_name) == EXPECTED


def test_an_incident_the_previous_release_ends_afterwards_reads_recovered(
    organizations,
):
    """The previous release, serving the new schema, ends an incident without a
    reason: the API still says how it ended."""
    call_command("migrate_all", "--no-input", verbosity=0)
    acme = organizations[0]
    query(
        acme.schema_name,
        "UPDATE {}.incidents SET resolved_at = now() WHERE resolved_at IS NULL",
    )

    with acme:
        incident = Incident.objects.get(cause="open")

    assert incident.closed_reason is None
    assert incident.ending == Incident.ClosedReason.RECOVERED
