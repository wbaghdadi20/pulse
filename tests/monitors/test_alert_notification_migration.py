"""monitors 0036 in two organizations and the template: alerts gain notification_id,
their old delivery columns keep their place with database defaults for one release,
and it undoes and comes back (docs/adr/0054)."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection

from monitors.models import Alert, Incident
from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0035_kept_after_purge")

COLUMNS = """
SELECT column_name::text, column_default
FROM information_schema.columns
WHERE table_schema = %s AND table_name = 'alerts'
  AND column_name IN ('notification_id', 'status', 'attempts', 'sent_at')
ORDER BY column_name
"""


def columns(schema: str) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(COLUMNS, [schema])
        return [tuple(row) for row in cursor.fetchall()]


AFTER = [
    ("attempts", "0"),
    ("notification_id", None),
    ("sent_at", None),
    ("status", "'pending'::character varying"),
]


def test_it_applies_undoes_and_applies_again(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    for schema in every:
        assert columns(schema) == AFTER

    for schema in every:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
        assert columns(schema) == [
            ("attempts", None),
            ("sent_at", None),
            ("status", None),
        ]

    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in every:
        assert columns(schema) == AFTER


def test_both_releases_insert_alerts_into_the_new_table(acme):
    with acme:
        incident = Incident.objects.create(monitor=create_monitor(), cause="down")
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO alerts (incident_id, kind, status, attempts, created_at, sent_at)"
                " VALUES (%s, 'opened', 'sent', 1, now(), now()) RETURNING id",
                [incident.pk],
            )
            (previous,) = cursor.fetchone()
        current = Alert.objects.create(incident=incident, kind=Alert.Kind.RESOLVED)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, status, attempts, sent_at, notification_id FROM alerts"
                " ORDER BY id"
            )
            rows = cursor.fetchall()

    assert [row[0] for row in rows] == [previous, current.pk]
    assert rows[0][1:3] == ("sent", 1)
    assert rows[1][1:] == ("pending", 0, None, None)
