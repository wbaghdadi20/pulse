"""migrate_all's preflight: each check asked in every organization whose schema has
not applied the migration it guards, before any schema is migrated."""

import io
from collections.abc import Iterator
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ProgrammingError, connection
from django.db.migrations.loader import MigrationLoader

from orgs import preflight
from orgs.management.commands import migrate_all
from orgs.preflight import Check, Refusal
from orgs.template import _compose
from tests.conftest import organization_row

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

PROBLEM = "something this version refuses"
NOT_WRITTEN = ("monitors", "9999_not_written")


class Asked:
    """A check's `find`: notes the schema its SQL runs in, and refuses monitor 7."""

    def __init__(self) -> None:
        self.schemas: list[str] = []

    def __call__(self, cursor: Any) -> list[int]:
        cursor.execute("SELECT (current_schemas(false))[1]")
        self.schemas.append(cursor.fetchone()[0])
        return [7]


def test_a_check_is_asked_in_every_organization_its_migration_has_not_reached(
    acme, globex
):
    asked = Asked()

    report = preflight.run([Check(NOT_WRITTEN, PROBLEM, asked)])

    assert asked.schemas == [acme.schema_name, globex.schema_name]
    assert report.organizations == 2
    assert report.refusals == [
        Refusal("acme", 7, PROBLEM),
        Refusal("globex", 7, PROBLEM),
    ]
    assert str(report.refusals[0]) == f"acme, monitor 7: {PROBLEM}"


def test_a_check_is_not_asked_where_its_migration_is_applied():
    asked = Asked()

    report = preflight.run([Check(("monitors", "0001_initial"), PROBLEM, asked)])

    assert asked.schemas == []
    assert report == preflight.Report(organizations=2, refusals=[])


def test_an_organization_without_its_schema_is_left_to_the_migration(acme, globex):
    organization_row("Broken", "broken")
    asked = Asked()

    report = preflight.run([Check(NOT_WRITTEN, PROBLEM, asked)])

    assert asked.schemas == [acme.schema_name, globex.schema_name]
    assert report.organizations == 2


def test_a_schema_without_the_checks_app_has_no_rows_to_refuse(acme, globex):
    """A schema whose migration stopped before the app's first one: its tables do
    not exist yet."""
    empty = organization_row("Empty", "empty")
    with connection.cursor() as cursor:
        cursor.execute(_compose("CREATE SCHEMA {}", empty.schema_name))
        cursor.execute(
            _compose(
                "CREATE TABLE {}.django_migrations (app text, name text)",
                empty.schema_name,
            )
        )
    asked = Asked()

    report = preflight.run([Check(NOT_WRITTEN, PROBLEM, asked)])

    assert asked.schemas == [acme.schema_name, globex.schema_name]
    assert report.organizations == 3


@pytest.fixture
def first_install() -> Iterator[None]:
    """No organizations table yet, as before migrate_all's first run."""
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE public.organizations RENAME TO not_yet")
    yield
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE public.not_yet RENAME TO organizations")


def test_a_database_before_its_first_migration_has_nothing_to_check(first_install):
    asked = Asked()

    report = preflight.run([Check(NOT_WRITTEN, PROBLEM, asked)])

    assert report == preflight.Report(organizations=0, refusals=[])
    assert asked.schemas == []


# --- in migrate_all -------------------------------------------------------------


def test_migrate_all_migrates_no_schema_while_a_check_refuses(
    monkeypatch, schemas_migrated
):
    monkeypatch.setattr(
        migrate_all, "PREFLIGHT_CHECKS", [Check(NOT_WRITTEN, PROBLEM, Asked())]
    )

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert str(error.value).splitlines() == [
        "migrate_all changed nothing: this version refuses 2 monitors. Change or "
        "delete each with the version that is running, then run it again (README, "
        "Troubleshooting):",
        f"  acme, monitor 7: {PROBLEM}",
        f"  globex, monitor 7: {PROBLEM}",
    ]
    assert schemas_migrated == []


def test_a_monitor_two_checks_refuse_is_counted_once(monkeypatch):
    checks = [Check(NOT_WRITTEN, PROBLEM, Asked()), Check(NOT_WRITTEN, "else", Asked())]
    monkeypatch.setattr(migrate_all, "PREFLIGHT_CHECKS", checks)

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight")

    lines = str(error.value).splitlines()
    assert "this version refuses 2 monitors." in lines[0]
    assert len(lines) == 5


def test_a_check_that_fails_names_its_organization_and_migrates_nothing(
    monkeypatch, schemas_migrated
):
    def broken(cursor: Any) -> list[int]:
        raise ProgrammingError('column "expected_status" does not exist')

    monkeypatch.setattr(
        migrate_all, "PREFLIGHT_CHECKS", [Check(NOT_WRITTEN, PROBLEM, broken)]
    )

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert str(error.value) == (
        "The preflight failed in acme; migrate_all changed nothing: "
        'column "expected_status" does not exist'
    )
    assert schemas_migrated == []


def test_the_preflight_alone_says_what_it_found_and_migrates_nothing(
    monkeypatch, schemas_migrated
):
    out = io.StringIO()

    call_command("migrate_all", "--preflight", stdout=out)

    assert out.getvalue() == "Nothing to refuse in 2 organizations.\n"
    monkeypatch.setattr(
        migrate_all, "PREFLIGHT_CHECKS", [Check(NOT_WRITTEN, PROBLEM, Asked())]
    )
    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight")
    assert str(error.value).startswith(
        "migrate_all would migrate nothing: this version refuses 2 monitors."
    )
    assert schemas_migrated == []


def test_every_check_of_migrate_all_guards_a_migration_of_this_code():
    on_disk = MigrationLoader(None, ignore_no_migrations=True).graph.nodes

    assert migrate_all.PREFLIGHT_CHECKS
    for check in migrate_all.PREFLIGHT_CHECKS:
        assert check.migration in on_disk, check
