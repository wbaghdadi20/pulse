"""notifications 0010 and monitors 0046 to 0049 on two organizations and the template: every
destination not purged gets a route, so that each still hears what it did; one the
previous release makes afterwards gets one too; all of it undoes and applies again
(docs/adr/0070)."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction

from monitors import models
from orgs import services as orgs
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = [
    ("monitors", "0045_coverage_line"),
    ("notifications", "0009_no_url_fingerprint"),
]
# As the previous release inserts one: it names no column it does not know.
DESTINATION = """
INSERT INTO {}.destinations
    (scope, membership_id, name, type, config, status, deleted_at, purge_after, purged_at)
VALUES (
    %(scope)s, %(member)s, %(name)s, 'email', '[]', %(status)s,
    CASE WHEN %(deleted)s THEN now() END, CASE WHEN %(deleted)s THEN now() END,
    CASE WHEN %(purged)s THEN now() END
)
"""
OBJECTS = """
SELECT relname FROM pg_class WHERE relnamespace = %(schema)s::regnamespace
  AND relkind = 'r' AND relname IN
  ('alert_routes', 'route_tags', 'tags', 'monitor_tags', 'monitor_destinations')
UNION ALL
SELECT proname FROM pg_proc WHERE pronamespace = %(schema)s::regnamespace
  AND proname ~ '^routes?_of_'
UNION ALL
SELECT tgname FROM pg_trigger JOIN pg_class c ON c.oid = tgrelid
WHERE c.relnamespace = %(schema)s::regnamespace AND NOT tgisinternal
  AND tgname ~ '^(destination_|monitor_leaves)'
"""
MADE = {
    "alert_routes",
    "route_tags",
    "tags",
    "monitor_tags",
    "monitor_destinations",
    "route_of_new_destination",
    "routes_of_deleted_destination",
    "routes_of_emptied_destination",
    "routes_of_deleted_monitor",
    "destination_without_route",
    "destination_leaves_routes",
    "destination_emptied",
    "monitor_leaves_routes",
}


def execute(statement: str, params: Any = None) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return list(cursor.fetchall()) if cursor.description else []


def settled() -> None:
    """Until the deferred foreign keys are checked, Postgres refuses to ALTER."""
    execute("SET CONSTRAINTS ALL IMMEDIATE")
    execute("SET CONSTRAINTS ALL DEFERRED")


def migrate_back(schema: str) -> None:
    settled()
    for before in BEFORE:
        call_command("migrate_schemas", *before, schema_name=schema, verbosity=0)


def migrate() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


def insert(
    org: Organization,
    name: str,
    status: str = "active",
    scope: str = "organization",
    deleted: bool = False,
    purged: bool = False,
) -> None:
    execute(
        _compose(DESTINATION, org.schema_name),
        {
            "scope": scope,
            "member": 7 if scope == "personal" else None,
            "name": name,
            "status": status,
            "deleted": deleted,
            "purged": purged,
        },
    )


def routed(org: Organization) -> list[tuple[Any, ...]]:
    return execute(
        _compose(
            "SELECT d.name, r.layer, r.enabled, r.is_fallback, r.min_severity,"
            " r.incident_kind, r.monitor_id, r.team_id, r.contact_id"
            " FROM {}.alert_routes r JOIN {}.destinations d ON d.id = r.destination_id"
            " ORDER BY d.name",
            *[org.schema_name] * 2,
        )
    )


def without_filters(*names: str) -> list[tuple[Any, ...]]:
    return [
        (name, "organization", True, False, 10, "", None, None, None) for name in names
    ]


def made(schema: str) -> set[str]:
    return {name for (name,) in execute(OBJECTS, {"schema": schema})}


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for schema in (acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA):
        migrate_back(schema)
        assert made(schema) == set()
    for org in (acme, globex):
        insert(org, "active")
        insert(org, "deleted", deleted=True)
        insert(org, "off", status="inactive")
        insert(org, "purged", deleted=True, purged=True)
        insert(org, "somebody's", scope="personal")
    return [acme, globex]


def test_every_destination_not_purged_gets_a_route_without_filters(organizations):
    """One switched back on or restored later must hear what it did, so it too."""
    migrate()

    for org in organizations:
        assert routed(org) == without_filters("active", "deleted", "off")
        assert made(org.schema_name) == MADE
    assert made(TEMPLATE_SCHEMA) == MADE


def test_one_the_previous_release_makes_meanwhile_gets_a_route_too(organizations):
    migrate()
    acme, globex = organizations

    insert(acme, "during")
    insert(acme, "during, somebody's", scope="personal")

    assert routed(acme) == without_filters("active", "deleted", "during", "off")
    assert routed(globex) == without_filters("active", "deleted", "off")


def test_back_and_forward_again_loses_routes_only(organizations):
    migrate()
    for org in organizations:
        migrate_back(org.schema_name)
        assert made(org.schema_name) == set()
        insert(org, "after the rollback")

    migrate()

    for org in organizations:
        assert routed(org) == without_filters(
            "active", "after the rollback", "deleted", "off"
        )


def test_the_last_step_undone_and_applied_again_gives_each_one_route(organizations):
    migrate()
    acme, _ = organizations
    call_command(
        "migrate_schemas",
        "monitors",
        "0048_alert_routes_monitors",
        schema_name=acme.schema_name,
        verbosity=0,
    )

    migrate()

    assert routed(acme) == without_filters("active", "deleted", "off")


def test_an_incident_of_the_previous_release_is_critical(organizations):
    acme, _ = organizations
    execute(
        _compose(
            "INSERT INTO {}.monitors (name, url, is_public, method, timeout_s,"
            " interval_s, created_at, next_check_at)"
            " VALUES ('erp', 'http://target:8000/', false, 'GET', 5, 60, now(), now())",
            acme.schema_name,
        )
    )
    incident = _compose(
        "INSERT INTO {}.incidents (monitor_id, kind, opened_at, resolved_at, cause)"
        " SELECT id, 'availability', now(), now(), '' FROM {}.monitors",
        *[acme.schema_name] * 2,
    )
    execute(incident)
    settled()

    migrate()
    execute(incident)

    for table in ("monitors", "incidents"):
        severities = execute(
            _compose("SELECT severity FROM {}." + table, acme.schema_name)
        )
        assert set(severities) == {(30,)}


@pytest.mark.usefixtures("schemas_migrated")
def test_a_new_organizations_triggers_write_in_its_own_schema(acme):
    org = orgs.create_organization("Initech", "initech", by="test")

    insert(org, "first")

    assert routed(org) == without_filters("first")
    assert routed(acme) == []
    execute(_compose("DELETE FROM {}.destinations", org.schema_name))
    assert routed(org) == []


def foreign_keys(org: Organization, table: str) -> set[str]:
    return {
        name
        for (name,) in execute(
            "SELECT conname FROM pg_constraint"
            " WHERE contype = 'f' AND conrelid = to_regclass(%s)",
            [f"{org.schema_name}.{table}"],
        )
    }


def test_the_foreign_keys_have_the_names_the_code_reads(acme):
    assert foreign_keys(acme, "alert_routes") == {
        models.ROUTE_DESTINATION_FOREIGN_KEY,
        models.ROUTE_MONITOR_FOREIGN_KEY,
        models.ROUTE_TEAM_FOREIGN_KEY,
    }
    assert models.ROUTE_TAG_FOREIGN_KEY in foreign_keys(acme, "route_tags")


@pytest.mark.parametrize(
    ("constraint", "columns", "values"),
    [
        ("ck_route_filters", "layer", "'team'"),
        ("ck_route_filters", "layer, contact_id", "'personal', 7"),
        ("ck_route_filters", "layer, is_fallback", "'personal', true"),
        ("ck_route_filters", "layer", "'monitor'"),
        ("ck_route_incident_kind", "layer, incident_kind", "'organization', 'disk'"),
        ("ck_route_severity", "layer, min_severity", "'organization', 15"),
        (
            "ck_route_disabled",
            "layer, disabled_reason",
            "'organization', 'target_purged'",
        ),
        (
            "ck_route_disabled",
            "layer, enabled, disabled_reason",
            "'organization', false, 'bored'",
        ),
    ],
)
def test_the_database_refuses_a_route_that_makes_no_sense(
    acme, constraint, columns, values
):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        execute(
            _compose(
                f"INSERT INTO {{}}.alert_routes (destination_id, {columns})"
                f" VALUES (1, {values})",
                acme.schema_name,
            )
        )

    assert constraint in str(refused.value)
