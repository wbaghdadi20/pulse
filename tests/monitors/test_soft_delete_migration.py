"""monitors 0027 in two organizations and the template: two nullable columns, a
name unique among live monitors only, and the way back, which needs every name
unique again."""

from datetime import timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.utils import timezone

from monitors.models import Monitor
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0026_incident_closed_reason_backfill")


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def columns(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'monitors'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def name_index(schema: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexdef FROM pg_indexes"
            " WHERE schemaname = %s AND indexname = 'uq_monitor_name'",
            [schema],
        )
        ((definition,),) = cursor.fetchall()
        return str(definition)


def query(schema: str, statement: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, schema))


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def schemas(organizations: list[Organization]) -> list[str]:
    return [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]


def test_forward_the_name_is_unique_among_live_monitors_only(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in schemas(organizations):
        assert {"deleted_at", "purge_after"} <= columns(schema), schema
        assert "WHERE (deleted_at IS NULL)" in name_index(schema), schema
    assert template.template_is_current()


def deleted_and_live_shop(org: Organization) -> None:
    now = timezone.now()
    with org:
        Monitor.objects.create(
            name="shop",
            url="http://target:8000/",
            timeout_s=5,
            interval_s=30,
            deleted_at=now,
            purge_after=now + timedelta(days=7),
        )
        Monitor.objects.create(
            name="shop", url="http://target:8000/", timeout_s=5, interval_s=30
        )
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def test_back_refuses_while_a_deleted_monitor_shares_a_live_ones_name(
    organizations,
):
    """Unapplying is for a planned stop: rename the deleted one first (ADR 0048)."""
    call_command("migrate_all", "--no-input", verbosity=0)
    acme = organizations[0]
    deleted_and_live_shop(acme)

    with pytest.raises(IntegrityError, match="uq_monitor_name"):
        migrate_back(acme.schema_name)


def test_back_works_once_the_deleted_one_is_renamed_and_applies_again(
    organizations,
):
    call_command("migrate_all", "--no-input", verbosity=0)
    acme = organizations[0]
    deleted_and_live_shop(acme)
    query(
        acme.schema_name,
        "UPDATE {}.monitors SET name = name || '-deleted' WHERE deleted_at IS NOT NULL",
    )

    for schema in schemas(organizations):
        migrate_back(schema)

    for schema in schemas(organizations):
        assert "deleted_at" not in columns(schema), schema
        assert "WHERE" not in name_index(schema), schema
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    with acme:
        assert sorted(Monitor.all_objects.values_list("name", flat=True)) == [
            "shop",
            "shop-deleted",
        ]
