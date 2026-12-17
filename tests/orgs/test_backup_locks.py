"""backup.py restores one organization and undoes that restore outside Django: it
takes Pulse's locks by number and reads Pulse's tables by name, so both must name
the same ones Pulse does."""

import re
from pathlib import Path

from django.db import connection

from orgs import checks, purge, template

from .test_backup_shared_tables import backup_tool

BACKUP = Path(__file__).resolve().parents[2] / "backup" / "backup.py"


def constant(name: str) -> int:
    (value,) = re.findall(rf"^{name} = ([\d_]+)$", BACKUP.read_text(), re.M)
    return int(value)


def test_the_backup_service_takes_the_lock_signups_take():
    assert constant("CLONE_LOCK") == template.CLONE_LOCK


def test_the_undo_tries_the_lock_migrate_all_holds_on_an_organization():
    assert constant("ORGANIZATION_LOCK") == purge.ORGANIZATION_LOCK


def test_the_undo_reads_an_organizations_tables_as_the_tenant_apps_tables(acme):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname FROM pg_class WHERE relnamespace = %s::regnamespace"
            f" AND relkind IN {backup_tool().TABLE_KINDS}"
            " AND relname <> 'django_migrations'",
            [acme.schema_name],
        )
        held = {name for (name,) in cursor.fetchall()}

    assert held == set(checks.tenant_tables())
