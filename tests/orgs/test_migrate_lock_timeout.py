"""migrate_all gives up on a lock instead of queueing every request behind it."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, LiteralString

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django_tenants.utils import schema_context  # noqa: TID251

from orgs.management.commands import migrate_all
from orgs.preflight import Check
from orgs.template import _compose
from orgs.tenancy import PUBLIC_SCHEMA
from tests.conftest import (
    clean_public,
    on_test_database,
    rows_in_public,
    schema_of,
)
from tests.orgs.test_migrate_all import last_monitors_migration

BEFORE = "0014_monitor_assignee"


@pytest.fixture
def autocommit(django_db_setup, django_db_blocker) -> Iterator[None]:
    """No test transaction, so another connection can hold a lock the command waits
    for; in public, as manage.py starts. It may write nothing in public."""
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        before = rows_in_public()
        with schema_context(PUBLIC_SCHEMA):  # noqa: TID251
            yield
        assert clean_public(before) == []


@pytest.fixture
def globex_behind(autocommit) -> Iterator[None]:
    """Globex one migration behind the code, committed; brought back afterwards."""
    call_command(
        "migrate_schemas",
        "monitors",
        BEFORE,
        schema_name=schema_of("globex"),
        verbosity=0,
    )
    try:
        yield
    finally:
        call_command("migrate_all", "--no-input", verbosity=0)


def lock_globex_monitors(mode: LiteralString) -> Iterator[Callable[[], None]]:
    """Another connection holds Globex's monitors in this mode until the function it
    gives is called (at most 15 s)."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    _compose(
                        f"LOCK TABLE {{}}.monitors IN {mode} MODE", schema_of("globex")
                    )
                )
                taken.set()
                done.wait(15)
        finally:
            connection.close()

    def release() -> None:
        done.set()
        thread.join(15)

    thread = threading.Thread(target=hold)
    thread.start()
    assert taken.wait(5)
    yield release
    release()


@pytest.fixture
def globex_monitors_read(globex_behind) -> Iterator[Callable[[], None]]:
    """The lock pg_dump takes on every table for its whole run."""
    yield from lock_globex_monitors("ACCESS SHARE")


@pytest.fixture
def globex_monitors_locked(globex_behind) -> Iterator[Callable[[], None]]:
    """The lock a migration of the table takes, or a schema being dropped."""
    yield from lock_globex_monitors("ACCESS EXCLUSIVE")


def lock_timeout() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        (value,) = cursor.fetchone()
    return str(value)


def test_a_migration_behind_a_backup_gives_up_names_its_schema_and_applies_after(
    globex_monitors_read, monkeypatch
):
    monkeypatch.setattr(migrate_all, "MIGRATE_LOCK_TIMEOUT_MS", 300)
    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    started = time.monotonic()

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert time.monotonic() - started < 5, "the lock timeout, not the 15 s held"
    assert str(error.value).startswith(f"Migrating {schema_of('globex')}, globex (")
    assert "not granted within 300 ms" in str(error.value)
    assert last_monitors_migration(schema_of("globex")) == BEFORE
    assert lock_timeout() == "0", "the connection does not keep the setting"

    globex_monitors_read()  # the dump is over
    call_command("migrate_all", "--no-input", verbosity=0)

    assert last_monitors_migration(schema_of("globex")) == newest[1]


def reads_monitors(cursor: Any) -> list[int]:
    cursor.execute("SELECT id FROM monitors")
    return []


def test_the_preflight_behind_a_lock_gives_up_names_the_organization_and_migrates_nothing(
    globex_monitors_locked, monkeypatch
):
    monkeypatch.setattr(migrate_all, "MIGRATE_LOCK_TIMEOUT_MS", 300)
    monkeypatch.setattr(
        migrate_all,
        "PREFLIGHT_CHECKS",
        [Check(("monitors", "9999_not_written"), "unused", reads_monitors)],
    )
    started = time.monotonic()

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight", verbosity=0)

    assert time.monotonic() - started < 5, "the lock timeout, not the 15 s held"
    assert str(error.value) == (
        "The preflight failed in globex; migrate_all changed nothing: a lock was not "
        "granted within 300 ms (a migration or a schema being dropped holds the "
        "table); run it again once that is over"
    )
    assert last_monitors_migration(schema_of("globex")) == BEFORE
    assert lock_timeout() == "0", "the connection does not keep the setting"


def test_connections_opened_after_the_command_have_no_timeout(autocommit):
    call_command("migrate_all", "--no-input", verbosity=0)
    assert lock_timeout() == "0"
    connection.close()

    assert lock_timeout() == "0", "the command's receiver is gone"


def test_migrations_wait_five_seconds_for_a_lock():
    assert migrate_all.MIGRATE_LOCK_TIMEOUT_MS == 5000
