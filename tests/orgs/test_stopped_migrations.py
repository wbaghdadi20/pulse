"""A migration that commits each statement by itself (atomic = False) can be stopped
between two: a lock not granted in time, a container killed. Whichever it was,
migrate_all run again ends where an undisturbed run does."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import count
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import schema_of

STATEMENTS = ("ALTER", "CREATE", "DROP", "INSERT", "SET CONSTRAINTS", "DELETE")
CONSTRAINTS_AND_INDEXES = """
SELECT conname, pg_get_constraintdef(oid), convalidated
FROM pg_constraint WHERE connamespace = %(schema)s::regnamespace
UNION ALL
SELECT relname, pg_get_indexdef(indexrelid), indisvalid
FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid
WHERE relnamespace = %(schema)s::regnamespace
"""


def structure(schemas: list[str]) -> dict[str, set[tuple[str, str, bool]]]:
    found = {}
    with connection.cursor() as cursor:
        for schema in schemas:
            cursor.execute(CONSTRAINTS_AND_INDEXES, {"schema": schema})
            found[schema] = set(cursor.fetchall())
    return found


@contextmanager
def stopped_after(statements: int) -> Iterator[list[str]]:
    """Fails right after the nth statement that writes, once Postgres has done it;
    gives those run so far, fewer when the block ended before."""
    done: list[str] = []

    def stop(execute: Callable[..., Any], sql: Any, *args: Any) -> Any:
        result = execute(sql, *args)
        text = str(sql).strip()
        migrating = "schema_releases" not in text and text.startswith(STATEMENTS)
        if migrating and len(done) < statements:
            done.append(text)
            if len(done) == statements:
                raise RuntimeError("stopped")
        return result

    with connection.execute_wrapper(stop):
        yield done


def migrate_all() -> None:
    call_command("migrate_all", "--no-input", verbosity=0)


@pytest.mark.parametrize(
    ("app", "before"),
    [
        ("monitors", "0045_coverage_line"),
        ("notifications", "0009_no_url_fingerprint"),
    ],
)
def test_a_run_stopped_after_any_statement_is_finished_by_the_next(
    autocommit, app, before
):
    schemas = [TEMPLATE_SCHEMA, schema_of("acme"), schema_of("globex")]
    undisturbed = structure(schemas)
    try:
        for nth in count(1):
            for schema in schemas:
                call_command(
                    "migrate_schemas", app, before, schema_name=schema, verbosity=0
                )
            with stopped_after(nth) as done:
                if ended := finishes():
                    assert len(done) < nth
            migrate_all()
            assert structure(schemas) == undisturbed, f"stopped after {done[-1]}"
            if ended:
                break
    finally:
        migrate_all()
    assert nth > len(schemas), "it was stopped in every schema"


def finishes() -> bool:
    try:
        migrate_all()
    except CommandError as exc:
        assert "stopped" in str(exc)
        return False
    return True
