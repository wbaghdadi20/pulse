"""monitors 0043 on two organizations and the template: each interval period gets the
moment its run of monitoring counts from, the trigger goes on writing it, and all of it
undoes and applies again (docs/adr/0065, part 2)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from monitors.models import FoldedHour, Monitor
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose, template_is_current
from tests.conftest import create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0042_check_day_time")
CREATED = datetime(2026, 10, 1, tzinfo=UTC)
HISTORY = datetime(2026, 11, 1, tzinfo=UTC)
DAY = timedelta(days=1)

ADDED = """
SELECT to_regclass(%(schema)s || '.folded_hours') IS NOT NULL,
       (SELECT is_nullable FROM information_schema.columns
        WHERE table_schema = %(schema)s AND table_name = 'monitor_interval_periods'
          AND column_name = 'counts_from')
"""


def query(schema: str, statement: str, *params: Any) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, schema), params)
        return cursor.fetchall() if cursor.description else []


def added(schema: str) -> tuple[bool, str | None]:
    with connection.cursor() as cursor:
        cursor.execute(ADDED, {"schema": schema})
        (row,) = cursor.fetchall()
    return row[0], row[1]


def migrate_back(schema: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def old_monitor(org: Organization) -> int:
    """Made while the schema still has every column of this code's model."""
    with org:
        monitor = create_monitor(None, interval_s=10)
        Monitor.objects.filter(pk=monitor.pk).update(created_at=CREATED)
    return int(monitor.pk)


def write_its_history(org: Organization, monitor_id: int) -> None:
    """Created a month before the history began; its interval changed on the 2nd, it
    was deleted on the 3rd and restored on the 4th. The old trigger wrote the last."""
    query(org.schema_name, "DELETE FROM {}.monitor_interval_periods")
    for interval_s, since, until in (
        (10, HISTORY, HISTORY + DAY),
        (300, HISTORY + DAY, HISTORY + 2 * DAY),
        (300, HISTORY + 3 * DAY, None),
    ):
        query(
            org.schema_name,
            "INSERT INTO {}.monitor_interval_periods"
            " (monitor_id, interval_s, since, until) VALUES (%s, %s, %s, %s)",
            monitor_id,
            interval_s,
            since,
            until,
        )
    query(
        org.schema_name,
        "UPDATE {}.monitors SET interval_s = 60 WHERE id = %s",
        monitor_id,
    )


def counting(org: Organization) -> list[tuple[int, datetime]]:
    return [
        (interval_s, counts_from)
        for interval_s, counts_from in query(
            org.schema_name,
            "SELECT interval_s, counts_from FROM {}.monitor_interval_periods"
            " ORDER BY monitor_id, since",
        )
    ]


def test_it_applies_undoes_and_applies_again(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    monitors = {org.slug: old_monitor(org) for org in (acme, globex)}
    for schema in every:
        assert added(schema) == (True, "NO")
        migrate_back(schema)
        assert added(schema) == (False, None)
    for org in (acme, globex):
        write_its_history(org, monitors[org.slug])
    # Five seconds after its creation, at the 10 s of then; ten after its restore.
    created, restored = CREATED + timedelta(seconds=5), HISTORY + 3 * DAY
    restored += timedelta(seconds=10)
    want = [(10, created), (300, created), (300, restored), (60, restored)]

    migrate()

    assert template_is_current()
    for schema in every:
        assert added(schema) == (True, "NO")
    for org in (acme, globex):
        assert counting(org) == want
    # v0.2.0 changes an interval on the new schema: the trigger is the database's.
    query(
        acme.schema_name,
        "UPDATE {}.monitors SET interval_s = 30 WHERE id = %s",
        monitors["acme"],
    )
    assert counting(acme) == [*want, (30, restored)]
    assert counting(globex) == want
    with acme:
        assert not FoldedHour.objects.exists()

    for schema in every:
        migrate_back(schema)
    query(
        acme.schema_name,
        "UPDATE {}.monitors SET interval_s = 60 WHERE id = %s",
        monitors["acme"],
    )
    migrate()
    assert counting(acme) == [*want, (30, restored), (60, restored)]
