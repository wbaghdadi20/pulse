"""notifications 0005 and 0006 on a database with notifications and deliveries
written by the previous release, in two organizations and the template: a stripped
notification refuses content, a reason must be a code, both checks are validated,
the previous release's writes still work, a run stopped before validating runs
again, and it undoes."""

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

BEFORE = ("notifications", "0003_delivery_log_indexes")
COLUMN_ADDED = ("notifications", "0005_notification_content_purged_at")
CHECKS = import_module("notifications.migrations.0006_content_purged_checks")
NAMES = ("ck_notification_content_purged", "ck_delivery_reason_code")


def migrate_back(schema: str, to: tuple[str, str] = BEFORE) -> None:
    call_command("migrate_schemas", *to, schema_name=schema, verbosity=0)


def every_schema(organizations: list[Organization]) -> list[str]:
    return [TEMPLATE_SCHEMA] + [org.schema_name for org in organizations]


def run(schema: str, statement: str, params: list[Any] | None = None) -> list[Any]:
    """Each {} in the statement is the schema."""
    with connection.cursor() as cursor:
        cursor.execute(_compose(statement, *[schema] * statement.count("{}")), params)
        return list(cursor.fetchall()) if cursor.description else []


def validated(schema: str) -> dict[str, bool]:
    return dict(
        run(
            schema,
            "SELECT c.conname, c.convalidated FROM pg_constraint c"
            " JOIN pg_class t ON t.oid = c.conrelid"
            " JOIN pg_namespace n ON n.oid = t.relnamespace"
            " WHERE c.conname = ANY(%s) AND n.nspname = %s",
            [list(NAMES), schema],
        )
    )


def refused(schema: str, statement: str, params: list[Any] | None = None) -> str | None:
    try:
        with transaction.atomic():
            run(schema, statement, params)
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def strip_with_content(schema: str) -> str | None:
    return refused(
        schema,
        "UPDATE {}.notifications SET content_purged_at = now(), payload = %s::jsonb",
        ['{"body": {"monitor": "erp-login"}}'],
    )


def reason_in_words(schema: str) -> str | None:
    return refused(schema, "UPDATE {}.deliveries SET reason = 'the relay said no'")


def write_as_before(org: Organization) -> None:
    """A destination, a notification and a failed delivery, with the models as they
    were."""
    old = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    now = timezone.now()
    stamp = now.timestamp()
    with org:
        destination = old.get_model("notifications", "Destination").objects.create(
            scope="organization",
            name=f"mail {stamp}",
            type="email",
            config={"to": "oncall@acme.test"},
        )
        notification = old.get_model("notifications", "Notification").objects.create(
            kind="incident.opened",
            payload={"body": {"monitor": "erp-login"}},
            dedup_key=f"alert:{stamp}",
            ordering_key="incident:1",
            sequence=1,
            closes=False,
            group_key="monitor:1",
            occurred_at=now,
        )
        old.get_model("notifications", "Delivery").objects.create(
            notification=notification,
            destination=destination,
            ordering_key="incident:1",
            sequence=1,
            status="failed",
            reason="receiver_refused",
            next_attempt_at=now,
            age_from=now,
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


def test_a_stripped_notification_refuses_content_and_a_reason_must_be_a_code(
    organizations,
):
    call_command("migrate_all", "--no-input", verbosity=0)

    for org in organizations:
        assert strip_with_content(org.schema_name) == NAMES[0]
        assert reason_in_words(org.schema_name) == NAMES[1]
    assert template.template_is_current()


def test_both_checks_are_validated_everywhere(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in every_schema(organizations):
        assert validated(schema) == dict.fromkeys(NAMES, True), schema


def test_the_previous_release_still_writes_notifications_and_deliveries(
    organizations,
):
    call_command("migrate_all", "--no-input", verbosity=0)

    write_as_before(organizations[0])

    assert run(
        organizations[0].schema_name,
        "SELECT count(*), count(content_purged_at) FROM {}.notifications",
    ) == [(2, 0)]


def test_it_undoes_and_applies_again(organizations):
    call_command("migrate_all", "--no-input", verbosity=0)

    for schema in every_schema(organizations):
        migrate_back(schema)

    acme = organizations[0].schema_name
    assert reason_in_words(acme) is None
    assert not run(
        acme,
        "SELECT 1 FROM information_schema.columns WHERE table_schema = %s"
        " AND table_name = 'notifications' AND column_name = 'content_purged_at'",
        [acme],
    )
    run(acme, "UPDATE {}.deliveries SET reason = 'receiver_refused'")
    call_command("migrate_all", "--no-input", verbosity=0)
    assert validated(acme) == dict.fromkeys(NAMES, True)


def test_a_run_stopped_before_validating_runs_again(organizations):
    """The column recorded, both checks added NOT VALID but not recorded: as a stop
    during a VALIDATE leaves them. Every statement runs again."""
    for schema in every_schema(organizations):
        migrate_back(schema, COLUMN_ADDED)
    acme = organizations[0]
    with acme, connection.cursor() as cursor:
        cursor.execute(CHECKS.PAYLOAD_CHECK)
        cursor.execute(CHECKS.REASON_CHECK)
    assert validated(acme.schema_name) == dict.fromkeys(NAMES, False)

    call_command("migrate_all", "--no-input", verbosity=0)

    assert validated(acme.schema_name) == dict.fromkeys(NAMES, True)
    assert strip_with_content(acme.schema_name) == NAMES[0]


def test_only_the_checks_run_outside_a_transaction():
    """Else ADD CONSTRAINT's ACCESS EXCLUSIVE lock is held through the scan. The
    column is added in a transaction, so a stop never leaves it half done."""
    column = import_module(
        "notifications.migrations.0005_notification_content_purged_at"
    )

    assert CHECKS.Migration.atomic is False
    assert column.Migration.atomic is True
