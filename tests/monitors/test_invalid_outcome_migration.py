"""monitors 0031 and 0032 on a database with checks and hours written by the
previous release, in two organizations and the template: `invalid` is accepted,
anything else unknown still refused by name, old hours read 0 invalid checks, the
previous release's writes still work, a run stopped on the constraint runs again,
and it undoes."""

from importlib import import_module
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.db import violated_constraint
from orgs import template
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA, _compose

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0030_monitor_team_periods")
COLUMN_ADDED = ("monitors", "0031_invalid_check_outcome")
SWAP = import_module("monitors.migrations.0032_check_outcome_allows_invalid")


def migrate_back(schema: str, to: tuple[str, str] = BEFORE) -> None:
    call_command("migrate_schemas", *to, schema_name=schema, verbosity=0)


def validated(schema: str) -> list[tuple[bool]]:
    return with_params(
        schema,
        "SELECT c.convalidated FROM pg_constraint c"
        " JOIN pg_class t ON t.oid = c.conrelid"
        " JOIN pg_namespace n ON n.oid = t.relnamespace"
        " WHERE c.conname = 'ck_check_outcome' AND n.nspname = %s",
        [schema],
    )


def query(schema: str, statement: str) -> list[tuple[Any, ...]]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")))
        return list(cursor.fetchall())


def with_params(schema: str, statement: str, params: list[Any]) -> list[Any]:
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")), params)
        return list(cursor.fetchall())


def refused(schema: str, outcome: str) -> str | None:
    try:
        with transaction.atomic():
            with_params(
                schema,
                "INSERT INTO {}.checks (monitor_id, checked_at, outcome, latency_ms)"
                " SELECT id, now(), %s, 10 FROM {}.monitors LIMIT 1 RETURNING id",
                [outcome],
            )
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def write_as_before(org: Organization) -> None:
    """A monitor, a check and an hour, written with the models as they were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name=f"before {timezone.now().timestamp()}",
            url="http://target:8000/",
            timeout_s=5,
            interval_s=30,
        )
        old.get_model("monitors", "Check").objects.create(
            monitor=monitor, outcome="down", status_code=503, latency_ms=10
        )
        old.get_model("monitors", "CheckHour").objects.create(
            monitor=monitor,
            hour="2026-12-01T10:00:00Z",
            checks=120,
            failures=7,
            latency_buckets={"16": 120},
        )
        # Deferred foreign keys are checked at the commit, which never comes in a
        # test: until checked, Postgres refuses to ALTER the tables that hold them.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


@pytest.fixture
def organizations(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
        write_as_before(org)
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_invalid_is_accepted_and_an_unknown_outcome_still_refused(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert refused(org.schema_name, "invalid") is None
        assert refused(org.schema_name, "bogus") == "ck_check_outcome"
    assert template.template_is_current()


def test_the_constraint_is_validated_everywhere(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        assert validated(schema) == [(True,)], schema


def test_hours_summed_up_before_read_no_invalid_checks(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert query(
            org.schema_name,
            "SELECT checks, failures, invalid_checks FROM {}.check_hours",
        ) == [(120, 7, 0)]


def test_the_previous_release_still_writes_checks_and_hours(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    write_as_before(organizations[0])

    assert query(
        organizations[0].schema_name,
        "SELECT count(*), sum(invalid_checks) FROM {}.check_hours",
    ) == [(2, 0)]


def test_it_undoes_and_applies_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)
    schemas = [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]

    for schema in schemas:
        migrate_back(schema)

    acme = organizations[0].schema_name
    assert refused(acme, "invalid") == "ck_check_outcome"
    assert not with_params(
        acme,
        "SELECT 1 FROM information_schema.columns WHERE table_schema = %s"
        " AND table_name = 'check_hours' AND column_name = 'invalid_checks'",
        [acme],
    )
    call_command("migrate_all", "--no-input", verbosity=0)
    assert refused(acme, "invalid") is None


def test_a_run_stopped_before_the_swap_runs_again(organizations):
    """The column is added in a migration of its own, which a stop on the swap
    leaves recorded: the rerun starts at the swap."""
    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        migrate_back(schema, COLUMN_ADDED)

    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert refused(org.schema_name, "invalid") is None
        assert validated(org.schema_name) == [(True,)]


def test_a_run_stopped_after_the_swap_before_validating_runs_again(organizations):
    """The swap done but not recorded, the constraint NOT VALID: as a stop during
    VALIDATE leaves it. Both statements run again."""
    for schema in [org.schema_name for org in organizations] + [TEMPLATE_SCHEMA]:
        migrate_back(schema, COLUMN_ADDED)
    acme = organizations[0]
    with acme, connection.cursor() as cursor:
        cursor.execute(SWAP.ALLOW_INVALID)
    assert validated(acme.schema_name) == [(False,)]

    call_command("migrate_all", "--no-input", verbosity=0)

    assert validated(acme.schema_name) == [(True,)]
    assert refused(acme.schema_name, "bogus") == "ck_check_outcome"


def test_only_the_swap_runs_outside_a_transaction():
    """Else the swap's ACCESS EXCLUSIVE lock is held through the scan. The column
    is added in a transaction, so a stop never leaves it half done."""
    column = import_module("monitors.migrations.0031_invalid_check_outcome")

    assert SWAP.Migration.atomic is False
    assert column.Migration.atomic is True
    assert [type(op).__name__ for op in SWAP.Migration.operations] == [
        "SeparateDatabaseAndState"
    ]
