"""monitors 0023 on a database with monitors in two organizations and the template:
each monitor's one expected code becomes its list of codes, so it passes and fails
the same answers; while a monitor of any organization expects a code outside 200 to
599, migrate_all names every one and migrates nothing, and the migration alone
refuses in its schema; and it undoes."""

from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from monitors.models import CheckOutcome, Monitor
from monitors.verdict import Observation, judge
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose
from tests.conftest import create_monitor
from tests.orgs.test_migrate_all import last_monitors_migration
from tests.orgs.test_schemas import catalog

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0022_check_hour_breakdown")
PROBLEM = "an expected status outside 200 to 599"
ANSWERS = [200, 201, 204, 299, 301, 302, 404, 418, 500, 503, 599]
NEW_COLUMNS = {"expected_status_classes", "expected_status_codes"}


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall())


def columns(schema: str) -> dict[str, str | None]:
    """The monitors table's columns and their defaults."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, column_default FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'monitors'",
            [schema],
        )
        return dict(cursor.fetchall())


def monitors_in(org: Organization, **expected: int) -> dict[str, int]:
    """A monitor per name, expecting its code, written as the older code could: no
    validator runs, and the table has the columns it had then."""
    old = MigrationLoader(None, ignore_no_migrations=True).project_state(BEFORE).apps
    with org:
        created = {
            name: old.get_model("monitors", "Monitor").objects.create(
                name=name,
                url="http://target:8000/",
                timeout_s=5,
                interval_s=30,
                expected_status=code,
            )
            for name, code in expected.items()
        }
    # The foreign keys are checked at the commit, which never comes in a test: until
    # checked, Postgres refuses to ALTER the table that holds them.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return {name: int(monitor.pk) for name, monitor in created.items()}


@pytest.fixture
def behind(acme, globex) -> tuple[Organization, Organization]:
    """acme, globex and the template before the migration, as a database is before
    the release that brings it."""
    for schema in (acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA):
        migrate_back(schema)
    return acme, globex


def assert_still_behind(*orgs: Organization) -> None:
    for org in orgs:
        assert last_monitors_migration(org.schema_name) == BEFORE[1], org.slug


def passes(monitor: Monitor, status_code: int) -> bool:
    verdict = judge(Observation(status_code=status_code, latency_ms=80), monitor, None)
    return verdict.outcome == CheckOutcome.UP


# --- forward -------------------------------------------------------------------------


def test_every_monitor_passes_and_fails_the_same_answers(behind):
    expected = {"ok": 200, "moved": 301, "teapot": 418}
    for org in behind:
        monitors_in(org, **expected)

    call_command("migrate_all", "--no-input", verbosity=0)

    for org in behind:
        with org:
            for monitor in Monitor.objects.order_by("name"):
                code = expected[monitor.name]
                assert monitor.expected_status_classes == [], monitor.name
                assert monitor.expected_status_codes == [code], monitor.name
                for status_code in ANSWERS:
                    assert passes(monitor, status_code) is (status_code == code), (
                        org.slug,
                        monitor.name,
                        status_code,
                    )
    assert template.template_is_current()


def test_new_monitors_expect_any_2xx_everywhere(behind):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in [org.schema_name for org in behind] + [TEMPLATE_SCHEMA]:
        found = columns(schema)
        assert "expected_status" not in found, schema
        assert found["expected_status_classes"] == (
            "'{2xx}'::character varying(3)[]"
        ), schema
        assert found["expected_status_codes"] == "'{}'::smallint[]", schema
    acme = behind[0]
    query(
        acme.schema_name,
        "INSERT INTO {}.monitors (name, url, is_public, method, timeout_s,"
        " interval_s, created_at, next_check_at)"
        " VALUES ('raw', 'http://target:8000/', false, 'GET', 5, 30, now(), now())"
        " RETURNING id",
    )
    assert query(
        acme.schema_name,
        "SELECT expected_status_classes, expected_status_codes FROM {}.monitors",
    ) == [(["2xx"], [])]


# --- refused -------------------------------------------------------------------------


def test_a_monitor_expecting_1xx_in_any_organization_stops_every_schema(
    behind, schemas_migrated
):
    acme, globex = behind
    in_acme = monitors_in(acme, fine=200, hints=103)
    in_globex = monitors_in(globex, processing=102, odd=600)

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert str(error.value).splitlines() == [
        "migrate_all changed nothing: this version refuses 3 monitors. Change or "
        "delete each with the version that is running, then run it again (README, "
        "Troubleshooting):",
        f"  acme, monitor {in_acme['hints']}: {PROBLEM}",
        f"  globex, monitor {in_globex['processing']}: {PROBLEM}",
        f"  globex, monitor {in_globex['odd']}: {PROBLEM}",
    ]
    assert schemas_migrated == []
    assert_still_behind(acme, globex)


def test_the_preflight_alone_names_them_and_changes_nothing(behind, schemas_migrated):
    acme, globex = behind
    in_acme = monitors_in(acme, processing=102)
    in_globex = monitors_in(globex, hints=103)

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight", verbosity=0)

    assert str(error.value).startswith("migrate_all would migrate nothing:")
    assert str(error.value).splitlines()[1:] == [
        f"  acme, monitor {in_acme['processing']}: {PROBLEM}",
        f"  globex, monitor {in_globex['hints']}: {PROBLEM}",
    ]
    assert schemas_migrated == []
    assert_still_behind(acme, globex)


def test_once_they_are_changed_every_schema_is_migrated(behind):
    acme, globex = behind
    refused = monitors_in(globex, processing=102)["processing"]
    with pytest.raises(CommandError):
        call_command("migrate_all", "--no-input", verbosity=0)

    with globex, connection.cursor() as cursor:
        cursor.execute(
            "UPDATE monitors SET expected_status = 200 WHERE id = %s", [refused]
        )
    call_command("migrate_all", "--no-input", verbosity=0)

    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    for org in behind:
        assert last_monitors_migration(org.schema_name) == newest[1], org.slug
    with globex:
        assert Monitor.objects.get(pk=refused).expected_status_codes == [200]


@pytest.mark.parametrize("code", [102, 600])
def test_the_migration_alone_still_refuses_in_its_schema(behind, code):
    acme, globex = behind
    refused = monitors_in(globex, refused=code)["refused"]

    with pytest.raises(RuntimeError) as error:
        call_command("migrate_schemas", "monitors", schema_name=globex.schema_name)

    assert f"monitor {refused}" in str(error.value)
    assert PROBLEM in str(error.value)
    assert_still_behind(globex)


# --- back ----------------------------------------------------------------------------


def test_back_each_monitor_has_one_code_again(behind):
    acme, globex = behind
    monitors_in(acme, moved=301, teapot=418)
    monitors_in(globex, ok=200)
    # The template first, as the README's steps go back.
    schemas = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    before = {schema: catalog(schema) for schema in schemas}
    call_command("migrate_all", "--no-input", verbosity=0)
    with acme:
        for name, classes, codes in [
            ("any-2xx", ["2xx"], []),
            ("two-codes", [], [204, 301]),
            ("redirect-or-ok", ["3xx"], [200]),
            ("gone", ["4xx"], [503]),
        ]:
            create_monitor(
                name=name, expected_status_classes=classes, expected_status_codes=codes
            )

    for schema in schemas:
        migrate_back(schema)

    assert query(
        acme.schema_name, "SELECT name, expected_status FROM {}.monitors ORDER BY name"
    ) == [
        ("any-2xx", 200),
        ("gone", 400),
        ("moved", 301),
        ("redirect-or-ok", 200),
        ("teapot", 418),
        ("two-codes", 204),
    ]
    assert query(
        globex.schema_name, "SELECT name, expected_status FROM {}.monitors"
    ) == [("ok", 200)]
    for schema in schemas:
        assert catalog(schema) == before[schema], schema
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert template.template_is_current()
    with acme:
        assert Monitor.objects.get(name="moved").expected_status_codes == [301]
