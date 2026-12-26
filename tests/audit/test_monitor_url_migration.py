"""audit 0002 on entries written before it, in two organizations and the template: a
monitor's URL keeps only its origin and a destination's loses its fingerprint, each
change of either marked; nothing else changes, and undoing then applying it again
changes nothing more."""

import json
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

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

CHANGED = {"after": True}


def hook(url: str, fingerprint: str | None = None) -> dict[str, str]:
    """A destination's shown configuration, with its fingerprint as once recorded."""
    kept = {} if fingerprint is None else {"url_fingerprint": fingerprint}
    return {"url": url, **kept}


HOOKS = "https://hooks.example.com/…"
ALERTS = "https://alerts.example.net/…"
SLACK = "https://hooks.slack.com/services/T0/B0/…"

# What the code before audit 0002 wrote, and what each entry must hold after it.
WRITTEN_AND_EXPECTED: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    (
        "monitor.created",
        {"name": {"after": "backend"}, "url": {"after": QUERY}},
        {"name": {"after": "backend"}, "url": {"after": SHOWN}},
    ),
    (
        "monitor.updated",
        {"url": {"before": QUERY, "after": PLAIN}},
        {"url_changed": CHANGED},
    ),
    (
        "monitor.updated",
        {
            "url": {"before": TARGET, "after": PATH},
            "interval_s": {"before": 30, "after": 60},
        },
        {
            "url": {"before": "http://target:8000/…", "after": SHOWN},
            "url_changed": CHANGED,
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
            "name": {"before": "backend"},
            "deleted_at": {"after": "2026-12-12T10:00:00Z"},
        },
    ),
    (
        "monitor.created",
        {"url": {"after": WITH_USERINFO}},
        {"url": {"after": "http://api.example.com/…"}},
    ),
    ("monitor.created", {"url": {"after": UNREADABLE}}, {"url": {"after": "…"}}),
    (
        "monitor.created",
        {"url": {"after": f"https://api.example.com/{TOKEN}/…"}},
        {"url": {"after": SHOWN}},
    ),
    (
        "destination.created",
        {"name": {"after": "On-call"}, "config": {"after": hook(HOOKS, "befde498")}},
        {"name": {"after": "On-call"}, "config": {"after": hook(HOOKS)}},
    ),
    (
        "destination.updated",
        {
            "config": {
                "before": hook(HOOKS, "befde498"),
                "after": hook(HOOKS, "3f9a01c2"),
            },
            "status": {"before": "inactive", "after": "active"},
        },
        {
            "status": {"before": "inactive", "after": "active"},
            "credentials_changed": CHANGED,
        },
    ),
    (
        "destination.updated",
        {
            "config": {
                "before": hook(HOOKS, "befde498"),
                "after": hook(ALERTS, "3f9a01c2"),
            }
        },
        {
            "config": {"before": hook(HOOKS), "after": hook(ALERTS)},
            "credentials_changed": CHANGED,
        },
    ),
    (
        "destination.deleted",
        {"config": {"before": hook(SLACK, "3f9a01c2")}},
        {"config": {"before": hook(SLACK)}},
    ),
    (
        "destination.restored",
        {"config": {"after": hook(SLACK, "3f9a01c2")}},
        {"config": {"after": hook(SLACK)}},
    ),
]
# Entries the migration leaves as they are: those without a URL, and those the code
# writes since.
UNTOUCHED: list[tuple[str, dict[str, Any]]] = [
    ("monitor.moved", {"team_id": {"before": None, "after": 3}}),
    ("monitor.updated", {"interval_s": {"before": 30, "after": 60}}),
    ("monitor.created", {"url": {"after": SHOWN}}),
    ("monitor.updated", {"url_changed": CHANGED}),
    (
        "monitor.updated",
        {"url": {"before": SHOWN, "after": "…"}, "url_changed": CHANGED},
    ),
    (
        "destination.updated",
        {"config": {"before": {"to": "a@acme.test"}, "after": {"to": "b@acme.test"}}},
    ),
    (
        "destination.updated",
        {
            "config": {"before": hook(HOOKS), "after": hook(ALERTS)},
            "credentials_changed": CHANGED,
        },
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


def test_urls_keep_their_origin_only_and_the_output_only_counts(written_before, capfd):
    before = {org.schema_name: stored(org.schema_name) for org in written_before}

    call_command("migrate_all", "--no-input", verbosity=0)

    printed = "".join(capfd.readouterr())
    for org in written_before:
        rewritten = f"{org.schema_name}: {len(WRITTEN_AND_EXPECTED)} audit entries"
        assert rewritten in printed
    assert TOKEN not in printed and "example" not in printed

    expected = [changes for _, _, changes in WRITTEN_AND_EXPECTED]
    expected += [changes for _, changes in UNTOUCHED]
    for org in written_before:
        after = stored(org.schema_name)
        assert [row["changes"] for row in after] == expected, org.slug
        unchanged = [{**row, "changes": None} for row in before[org.schema_name]]
        assert [{**row, "changes": None} for row in after] == unchanged, org.slug
        text = text_of(org.schema_name)
        assert TOKEN not in text and "fingerprint" not in text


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
