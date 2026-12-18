"""audit 0002 on entries written before it, in two organizations and the template: a
monitor's URL in monitor.created, .updated and .deleted keeps only its origin and a
fingerprint, nothing else changes, and undoing then applying it again changes
nothing more."""

import json
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from core.shown_urls import fingerprint
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("audit", "0001_initial")
TOKEN = "s3cr3t-token-4d1f"
QUERY = f"https://api.example.com/health?api_key={TOKEN}"
PATH = f"https://api.example.com/status/{TOKEN}"
PLAIN = "https://api.example.com/health"
TARGET = "http://target:8000/health"
WITH_USERINFO = f"http://probe:{TOKEN}@api.example.com/health"
UNREADABLE = f"http://[x]/?api_key={TOKEN}"
SHOWN = "https://api.example.com/…"

# What the code before audit 0002 wrote, and what each entry must hold after it.
WRITTEN_AND_EXPECTED: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    (
        "monitor.created",
        {"name": {"after": "backend"}, "url": {"after": QUERY}},
        {
            "name": {"after": "backend"},
            "url": {"after": SHOWN},
            "url_fingerprint": {"after": fingerprint(QUERY)},
        },
    ),
    (
        "monitor.updated",
        {"url": {"before": QUERY, "after": PLAIN}},
        {
            "url_fingerprint": {
                "before": fingerprint(QUERY),
                "after": fingerprint(PLAIN),
            }
        },
    ),
    (
        "monitor.updated",
        {
            "url": {"before": TARGET, "after": PATH},
            "interval_s": {"before": 30, "after": 60},
        },
        {
            "url": {"before": "http://target:8000/…", "after": SHOWN},
            "url_fingerprint": {
                "before": fingerprint(TARGET),
                "after": fingerprint(PATH),
            },
            "interval_s": {"before": 30, "after": 60},
        },
    ),
    (
        "monitor.deleted",
        {
            "url": {"before": PATH},
            "name": {"before": "backend"},
            "deleted_at": {"after": "2026-12-12T10:00:00Z"},
        },
        {
            "url": {"before": SHOWN},
            "url_fingerprint": {"before": fingerprint(PATH)},
            "name": {"before": "backend"},
            "deleted_at": {"after": "2026-12-12T10:00:00Z"},
        },
    ),
    (
        "monitor.created",
        {"url": {"after": WITH_USERINFO}},
        {
            "url": {"after": "http://api.example.com/…"},
            "url_fingerprint": {"after": fingerprint(WITH_USERINFO)},
        },
    ),
    (
        "monitor.created",
        {"url": {"after": UNREADABLE}},
        {"url": {"after": "…"}, "url_fingerprint": {"after": fingerprint(UNREADABLE)}},
    ),
]
# Entries the migration leaves as they are: other actions, and one already in the
# shown form.
UNTOUCHED: list[tuple[str, dict[str, Any]]] = [
    (
        "destination.created",
        {
            "config": {
                "after": {
                    "url": "https://hooks.example.com/…",
                    "url_fingerprint": "befde498",
                }
            }
        },
    ),
    ("monitor.moved", {"team_id": {"before": None, "after": 3}}),
    (
        "monitor.created",
        {"url": {"after": SHOWN}, "url_fingerprint": {"after": fingerprint(QUERY)}},
    ),
]
COLUMNS = (
    "id",
    "actor_id",
    "actor_email",
    "actor_role",
    "actor_team_role",
    "action",
    "target_type",
    "target_id",
    "subject_email",
    "changes",
    "request_id",
    "at",
)


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def write_as_before(org: Organization) -> None:
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    entries = old.get_model("audit", "AuditEvent").objects
    with org:
        for action, changes in [
            *((action, written) for action, written, _ in WRITTEN_AND_EXPECTED),
            *UNTOUCHED,
        ]:
            entries.create(
                actor_id=1,
                actor_email="owner@example.com",
                actor_role="owner",
                action=action,
                target_type="monitor",
                target_id=7,
                changes=changes,
                request_id="req-1",
            )


def stored(schema: str) -> list[dict[str, Any]]:
    """Every entry of the schema, oldest first, as stored."""
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT {} FROM {} ORDER BY id").format(
                sql.SQL(", ").join(map(sql.Identifier, COLUMNS)),
                sql.Identifier(schema, "audit_events"),
            )
        )
        rows = [dict(zip(COLUMNS, row, strict=True)) for row in cursor.fetchall()]
    # Django's cursor hands jsonb back as text.
    return [{**row, "changes": json.loads(row["changes"])} for row in rows]


def applied(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT 1 FROM {} WHERE app = 'audit' AND name = %s").format(
                sql.Identifier(schema, "django_migrations")
            ),
            ["0002_monitor_urls_shown"],
        )
        return cursor.fetchone() is not None


def text_of(schema: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT row_to_json(e)::text FROM {} e").format(
                sql.Identifier(schema, "audit_events")
            )
        )
        return "\n".join(text for (text,) in cursor.fetchall())


@pytest.fixture
def written_before(acme, globex) -> list[Organization]:
    for schema in (TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name):
        migrate_back(schema)
    for org in (acme, globex):
        write_as_before(org)
    return [acme, globex]


def test_a_monitors_url_keeps_its_origin_and_fingerprint_only(written_before):
    before = {org.schema_name: stored(org.schema_name) for org in written_before}

    call_command("migrate_all", "--no-input", verbosity=0)

    expected = [changes for _, _, changes in WRITTEN_AND_EXPECTED]
    expected += [changes for _, changes in UNTOUCHED]
    for org in written_before:
        after = stored(org.schema_name)
        assert [row["changes"] for row in after] == expected, org.slug
        unchanged = [{**row, "changes": None} for row in before[org.schema_name]]
        assert [{**row, "changes": None} for row in after] == unchanged, org.slug
        assert TOKEN not in text_of(org.schema_name)


def test_the_template_applies_it_with_no_entries(written_before):
    call_command("migrate_all", "--no-input", verbosity=0)

    assert applied(TEMPLATE_SCHEMA)
    assert stored(TEMPLATE_SCHEMA) == []


def test_undoing_and_applying_it_again_changes_nothing_more(written_before):
    call_command("migrate_all", "--no-input", verbosity=0)
    once = {org.schema_name: stored(org.schema_name) for org in written_before}

    for org in written_before:
        migrate_back(org.schema_name)
        assert not applied(org.schema_name)
        assert stored(org.schema_name) == once[org.schema_name]
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in written_before:
        assert stored(org.schema_name) == once[org.schema_name]
