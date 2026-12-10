"""The template schema new organizations' schemas are cloned from (docs/adr/0026)."""

import logging
from functools import cache
from typing import LiteralString

from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from psycopg import sql

from . import releases
from .errors import TemplateNotReady
from .models import Organization

TEMPLATE_SCHEMA: str = settings.TENANT_BASE_SCHEMA
# Held exclusively while the template is migrated and shared by every clone, so the
# template is never copied while a migration of it is running.
TEMPLATE_LOCK = 7_011_984
# Held exclusively by every clone, after TEMPLATE_LOCK: organizations are created
# one at a time, waiting on this one lock (docs/adr/0026).
CLONE_LOCK = 7_011_985

log = logging.getLogger(__name__)


def lock_for_clone() -> None:
    """Until the caller's transaction ends, the template cannot be migrated and no
    other clone runs; then refuse a template behind the code."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", [TEMPLATE_LOCK])
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [CLONE_LOCK])
    check_template()


def clone_into(org: Organization) -> None:
    org.create_schema(verbosity=0)
    copy_migration_records(org.schema_name)
    releases.cloned(org.schema_name, TEMPLATE_SCHEMA)
    restore_constraint_names(org.schema_name)


# A clone's migrations are recorded from the code on disk, not copied. A template
# migrated by a newer release has more: the clone has their tables, so it gets
# their records too, and that release's migrate_all applies nothing to it.
_MISSING_RECORDS = """
INSERT INTO {}.django_migrations (app, name, applied)
SELECT t.app, t.name, t.applied FROM {}.django_migrations t
WHERE NOT EXISTS (
    SELECT FROM {}.django_migrations n WHERE n.app = t.app AND n.name = t.name
)
"""


def copy_migration_records(schema: str) -> int:
    """Record in a clone each migration the template has and it lacks. Returns how many."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(_MISSING_RECORDS, schema, TEMPLATE_SCHEMA, schema))
        return int(cursor.rowcount)


def migrate_template(verbosity: int = 0) -> None:
    """Create the template schema if it is missing, then apply what it lacks."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [TEMPLATE_LOCK])
    try:
        with connection.cursor() as cursor:
            cursor.execute(_compose("CREATE SCHEMA IF NOT EXISTS {}", TEMPLATE_SCHEMA))
        releases.started(TEMPLATE_SCHEMA)
        call_command(
            "migrate_schemas",
            tenant=True,
            schema_name=TEMPLATE_SCHEMA,
            interactive=False,
            verbosity=verbosity,
        )
        releases.finished(TEMPLATE_SCHEMA)
    finally:
        # migrate_schemas closes its connection when done, which already let go.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [TEMPLATE_LOCK])


def check_template() -> None:
    """Refuse to clone a template that lacks a tenant-app migration of the code: the
    clone would record it as applied without having its tables. A template ahead,
    migrated by the next release, is cloned with its records; one whose last run
    did not finish, or holding migrations this code was never proven to run on,
    is not (docs/adr/0041)."""
    applied = _template_migrations()
    recorded = releases.recorded(TEMPLATE_SCHEMA)
    if applied is None:
        problem = f"No {TEMPLATE_SCHEMA} schema: make migrate"
    elif lacking := _tenant_migrations() - applied:
        problem = (
            f"{TEMPLATE_SCHEMA} lacks {sorted(lacking)}: make migrate, with the code "
            "that is deployed"
        )
    elif recorded is None or not recorded.ready:
        problem = (
            f"{TEMPLATE_SCHEMA}'s last migration did not finish, or is running: "
            "make migrate, with the code that is deployed"
        )
    elif not recorded.runs_on(releases.RELEASE):
        problem = (
            f"{TEMPLATE_SCHEMA} holds the migrations of {recorded.newest_release}, "
            f"proven against {recorded.base_release or 'no earlier release'} only, "
            f"not this code's {releases.RELEASE}: run {recorded.newest_release}"
        )
    else:
        return
    log.error("organization not created: %s", problem)
    raise TemplateNotReady(problem)


def template_is_current() -> bool:
    return _template_migrations() == _tenant_migrations()


def _template_migrations() -> frozenset[tuple[str, str]] | None:
    """(app, name) of the tenant apps' migrations applied in the template; None if
    it does not exist."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT to_regclass(%s)",
            [_compose("{}.django_migrations", TEMPLATE_SCHEMA)],
        )
        (table,) = cursor.fetchone()
        if table is None:
            return None
        cursor.execute(
            _compose("SELECT app, name FROM {}.django_migrations", TEMPLATE_SCHEMA)
        )
        rows = cursor.fetchall()
    labels = _tenant_app_labels()
    return frozenset((app, name) for app, name in rows if app in labels)


def _tenant_app_labels() -> set[str]:
    return {
        config.label
        for config in apps.get_app_configs()
        if config.name in settings.TENANT_APPS
    }


@cache
def _tenant_migrations() -> frozenset[tuple[str, str]]:
    """(app, name) of every migration of the tenant apps, read from disk once."""
    graph = MigrationLoader(None, ignore_no_migrations=True).graph
    labels = _tenant_app_labels()
    return frozenset(node for node in graph.nodes if node[0] in labels)


# The clone function (pg-clone-schema, inside django-tenants) recreates UNIQUE
# constraints under Postgres's default names (uq_monitor_name -> monitors_name_key).
# The code maps violations to errors by name, so each gets the template's name back.
_RENAMED_CONSTRAINTS = """
SELECT cls.relname, made.conname, orig.conname
FROM pg_constraint orig
JOIN pg_class orig_cls ON orig_cls.oid = orig.conrelid
JOIN pg_namespace orig_ns ON orig_ns.oid = orig.connamespace
JOIN pg_class cls ON cls.relname = orig_cls.relname
JOIN pg_namespace ns ON ns.oid = cls.relnamespace
JOIN pg_constraint made ON made.conrelid = cls.oid
    AND made.contype = orig.contype
    AND pg_get_constraintdef(made.oid) = pg_get_constraintdef(orig.oid)
WHERE orig_ns.nspname = %s AND ns.nspname = %s
    AND orig.contype IN ('u', 'c', 'p', 'x') AND made.conname <> orig.conname
"""


def restore_constraint_names(schema: str) -> int:
    """Give a cloned schema's constraints the template's names. Returns how many."""
    with connection.cursor() as cursor:
        cursor.execute(_RENAMED_CONSTRAINTS, [TEMPLATE_SCHEMA, schema])
        renames = cursor.fetchall()
        for table, made, original in renames:
            cursor.execute(
                _compose(
                    "ALTER TABLE {}.{} RENAME CONSTRAINT {} TO {}",
                    schema,
                    table,
                    made,
                    original,
                )
            )
    return len(renames)


def _compose(statement: LiteralString, *identifiers: str) -> str:
    """SQL with each {} an identifier, quoted by psycopg: never an f-string."""
    return sql.SQL(statement).format(*map(sql.Identifier, identifiers)).as_string()
