"""monitors 0039 and teams 0004 on two organizations and the template: a target set
before them applies from the next UTC day, nothing earlier is made up, the previous
release's writes still work, and both undo (docs/adr/0065, part 3)."""

from datetime import UTC, date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.db import database_clock
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = [
    ("monitors", "0037_monitor_interval_periods"),
    ("teams", "0003_team_availability_target"),
]
TABLES = ("monitor_target_versions", "team_target_versions")


def migrate_back(schema: str) -> None:
    for app, name in BEFORE:
        call_command("migrate_schemas", app, name, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def query(schema: str, statement: str, *params: Any) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")), params)
        return list(cursor.fetchall()) if cursor.description else []


def versions(schema: str, owner: str) -> list[tuple[Any, ...]]:
    return query(
        schema,
        f"SELECT {owner}_id, effective_from, availability_target"
        f" FROM {{}}.{owner}_target_versions ORDER BY 1, 2",
    )


def tables(schema: str) -> list[str]:
    rows = query(
        schema,
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = %s AND table_name = ANY(%s) ORDER BY 1",
        schema,
        list(TABLES),
    )
    return [name for (name,) in rows]


def fill_as_before(org: Organization) -> dict[str, int]:
    """Monitors and teams with a target and without, one of them deleted, written
    with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    monitor = old.get_model("monitors", "Monitor").objects
    team = old.get_model("teams", "Team").objects
    fields = {"url": "http://target:8000/", "timeout_s": 5, "interval_s": 60}
    now = database_clock()
    with org:
        ids = {
            "with": monitor.create(name="a", availability_target="99.9", **fields).pk,
            "without": monitor.create(name="b", **fields).pk,
            "deleted": monitor.create(
                name="c",
                availability_target="99.5",
                deleted_at=now,
                purge_after=now + timedelta(days=30),
                **fields,
            ).pk,
            "team": team.create(name="ERP", availability_target="98").pk,
            "team without": team.create(name="Shop").pk,
        }
        # The foreign keys are checked at the commit, which never comes in a test:
        # until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return ids


def utc_tomorrow() -> date:
    return database_clock().astimezone(UTC).date() + timedelta(days=1)


def set_session_zone(zone: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('TimeZone', %s, true)", [zone])


def migrate_and_days(zone: str = "UTC") -> list[date]:
    """Migrate with the session in `zone`. The UTC tomorrows a backfill may have
    written: two if midnight passed meanwhile."""
    before = utc_tomorrow()
    set_session_zone(zone)
    migrate()
    # Django labels a time as UTC whatever the session's zone.
    set_session_zone("UTC")
    return [before, utc_tomorrow()]


def dated(day: date, *targets: tuple[int, str]) -> list[tuple[int, date, Decimal]]:
    return [(pk, day, Decimal(target)) for pk, target in targets]


Filled = dict[str, tuple[Organization, dict[str, int]]]


@pytest.fixture
def organizations(acme, globex) -> Filled:
    """acme, globex and the template before the history, each organization with its
    monitors and teams."""
    filled = {}
    for org in (acme, globex):
        migrate_back(org.schema_name)
        filled[org.slug] = (org, fill_as_before(org))
    migrate_back(TEMPLATE_SCHEMA)
    return filled


# Behind UTC and ahead of it: at any hour, one of the two is on another day than UTC.
@pytest.mark.parametrize("zone", ["Etc/GMT+12", "Pacific/Kiritimati"])
def test_a_target_set_before_the_migration_applies_from_the_next_utc_day(
    organizations, zone
):
    days = migrate_and_days(zone)

    # Each table is filled by one statement, so all its rows have one day.
    for org, ids in organizations.values():
        assert versions(org.schema_name, "monitor") in [
            dated(day, (ids["with"], "99.9"), (ids["deleted"], "99.5")) for day in days
        ]
        assert versions(org.schema_name, "team") in [
            dated(day, (ids["team"], "98")) for day in days
        ]
    assert versions(TEMPLATE_SCHEMA, "monitor") == []
    assert versions(TEMPLATE_SCHEMA, "team") == []
    assert template.template_is_current()


def test_what_v0_2_0_writes_on_the_new_schema_leaves_the_versions_alone(organizations):
    """It knows no target, and removes a monitor's row."""
    migrate()
    org, ids = organizations["globex"]
    schema = org.schema_name
    before = versions(schema, "monitor"), versions(schema, "team")

    query(
        schema,
        "INSERT INTO {}.monitors (name, url, method, timeout_s, interval_s, is_public,"
        " created_at, next_check_at)"
        " VALUES ('new', 'http://target:8000/', 'GET', 5, 60, false, now(), now())",
    )
    query(schema, "UPDATE {}.teams SET name = 'Other' WHERE id = %s", ids["team"])
    query(schema, "DELETE FROM {}.monitors WHERE id = %s", ids["with"])

    assert (versions(schema, "monitor"), versions(schema, "team")) == before


def test_they_undo_and_apply_again(organizations):
    migrate()
    every = [TEMPLATE_SCHEMA, *(org.schema_name for org, _ in organizations.values())]

    for schema in every:
        assert tables(schema) == list(TABLES)
        migrate_back(schema)
        assert tables(schema) == []
    for org, ids in organizations.values():
        query(
            org.schema_name,
            "UPDATE {}.monitors SET availability_target = NULL WHERE id = %s",
            ids["with"],
        )

    days = migrate_and_days()

    for org, ids in organizations.values():
        assert versions(org.schema_name, "monitor") in [
            dated(day, (ids["deleted"], "99.5")) for day in days
        ]
