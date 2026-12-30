"""core.migration_operations: concurrent outside a transaction, where a run stopped
part-way runs again; plain in a non-atomic migration inside one, where Postgres
refuses CONCURRENTLY; refused in an atomic migration."""

from collections.abc import Iterator
from typing import Any

import pytest
from django.db import NotSupportedError, connection
from django.db.migrations.loader import MigrationLoader
from django.db.models import PROTECT, ForeignKey, Index
from django.db.utils import IntegrityError

from core.migration_operations import (
    AddIndexConcurrently,
    RemoveForeignKeyIndexConcurrently,
    RemoveIndexConcurrently,
)
from monitors.models import Check
from tests.conftest import create_monitor

NAME = "checks_test_leftover"


def index_state() -> list[tuple[bool, bool]]:
    """(valid, unique) of the index NAME in the schema the connection is in."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indisvalid, indisunique FROM pg_index"
            " WHERE indexrelid = to_regclass(%s)",
            [NAME],
        )
        return list(cursor.fetchall())


def run(operation: Any, *, backwards: bool = False, atomic: bool = False) -> None:
    """The operation, on the checks table of the schema the connection is in, as a
    migration that is `atomic` or not runs it."""
    before = MigrationLoader(connection).project_state()
    after = before.clone()
    operation.state_forwards("monitors", after)
    with connection.schema_editor(atomic=atomic) as editor:
        if backwards:
            operation.database_backwards("monitors", editor, after, before)
        else:
            operation.database_forwards("monitors", editor, before, after)


def adding() -> AddIndexConcurrently:
    return AddIndexConcurrently(
        model_name="check", index=Index(fields=["monitor"], name=NAME)
    )


@pytest.fixture
def leftover(committed) -> Iterator[None]:
    """An invalid index named NAME, as a build that failed part-way leaves one: a
    unique build over two checks of one monitor. Dropped afterwards."""
    monitor = create_monitor(None)
    for _ in range(2):
        Check.objects.create(monitor=monitor, outcome="up", latency_ms=1)
    with pytest.raises(IntegrityError), connection.cursor() as cursor:
        cursor.execute(
            f"CREATE UNIQUE INDEX CONCURRENTLY {NAME} ON checks (monitor_id)"
        )
    assert index_state() == [(False, True)]
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {NAME}")


def test_a_build_that_failed_part_way_is_built_again(leftover):
    run(adding())

    assert index_state() == [(True, False)]


def put_back(removing: RemoveIndexConcurrently) -> None:
    """The way back from removing the index NAME, which builds it again."""
    state = MigrationLoader(connection).project_state()
    adding().state_forwards("monitors", state)
    without = state.clone()
    removing.state_forwards("monitors", without)
    with connection.schema_editor(atomic=False) as editor:
        removing.database_backwards("monitors", editor, without, state)


def test_a_rebuild_on_the_way_back_drops_the_leftover_too(leftover):
    put_back(RemoveIndexConcurrently(model_name="check", name=NAME))

    assert index_state() == [(True, False)]


@pytest.fixture
def built(committed) -> Iterator[None]:
    """The index NAME, valid, as a run that stopped after building it leaves it:
    the migration it belongs to is not recorded yet. Dropped afterwards."""
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE INDEX CONCURRENTLY {NAME} ON checks (monitor_id)")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {NAME}")


def test_an_index_a_stopped_run_built_is_kept(built):
    run(adding())

    assert index_state() == [(True, False)]


def test_an_index_a_stopped_run_built_back_is_kept(built):
    put_back(RemoveIndexConcurrently(model_name="check", name=NAME))

    assert index_state() == [(True, False)]


def test_an_atomic_migration_is_refused(committed):
    try:
        with pytest.raises(NotSupportedError, match="atomic = False"):
            run(adding(), atomic=True)

        assert index_state() == []
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {NAME}")


def test_outside_a_transaction_the_build_is_concurrent(committed):
    seen: list[str] = []

    def note(execute: Any, sql: str, *args: Any) -> Any:
        seen.append(sql)
        return execute(sql, *args)

    try:
        with connection.execute_wrapper(note):
            run(adding())
            run(adding(), backwards=True)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {NAME}")

    assert any(s.startswith("CREATE INDEX CONCURRENTLY") for s in seen), seen
    assert any(s.startswith("DROP INDEX CONCURRENTLY") for s in seen), seen


@pytest.mark.django_db
def test_inside_a_transaction_both_ways_still_run():
    run(adding())
    assert index_state() == [(True, False)]

    run(adding(), backwards=True)
    assert index_state() == []


# --- a foreign key's index ------------------------------------------------------------


def without_its_index(*, null: bool = True) -> RemoveForeignKeyIndexConcurrently:
    return RemoveForeignKeyIndexConcurrently(
        model_name="alert",
        name="notification",
        field=ForeignKey(
            "notifications.Notification",
            on_delete=PROTECT,
            null=null,
            blank=True,
            related_name="alerts",
            db_index=False,
        ),
    )


def on_alerts_notification() -> set[tuple[str, bool]]:
    """(name, valid) of the foreign key and of each index on alerts.notification_id."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname, convalidated FROM pg_constraint"
            " WHERE conrelid = 'alerts'::regclass AND contype = 'f'"
            " AND confrelid = 'notifications'::regclass"
            " UNION ALL SELECT indexrelid::regclass::text, indisvalid FROM pg_index"
            " WHERE indrelid = 'alerts'::regclass"
            " AND pg_get_indexdef(indexrelid) LIKE '%%(notification_id)%%'"
        )
        return set(cursor.fetchall())


def test_only_the_index_of_a_foreign_key_goes_and_comes_back(committed):
    before = on_alerts_notification()
    assert len(before) == 2
    seen: list[str] = []

    def note(execute: Any, sql: Any, *args: Any) -> Any:
        seen.append(str(sql))
        return execute(sql, *args)

    try:
        with connection.execute_wrapper(note):
            run(without_its_index())
            run(without_its_index())  # as after a stop before it was recorded
        (key,) = on_alerts_notification()
        assert key in before
    finally:
        run(without_its_index(), backwards=True)
        run(without_its_index(), backwards=True)

    assert on_alerts_notification() == before
    assert not [sql for sql in seen if "CONSTRAINT" in sql and "ALTER TABLE" in sql]
    assert [sql for sql in seen if sql.startswith("DROP INDEX CONCURRENTLY")]


def test_a_drop_stopped_part_way_is_finished(committed):
    """DROP INDEX CONCURRENTLY marks the index invalid first, then waits for the
    transactions that use the table: a lock timeout there leaves it."""
    before = on_alerts_notification()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE pg_index SET indisvalid = false"
                " WHERE indrelid = 'alerts'::regclass"
                " AND pg_get_indexdef(indexrelid) LIKE '%%(notification_id)%%'"
            )

        run(without_its_index())

        assert len(on_alerts_notification()) == 1
    finally:
        run(without_its_index(), backwards=True)
    assert on_alerts_notification() == before


def test_an_atomic_migration_that_drops_a_foreign_keys_index_is_refused(committed):
    with pytest.raises(NotSupportedError, match="atomic = False"):
        run(without_its_index(), atomic=True)


def test_a_change_of_more_than_the_index_is_refused(committed):
    before = on_alerts_notification()

    with pytest.raises(ValueError, match="alert.notification changes in more than"):
        run(without_its_index(null=False))

    assert on_alerts_notification() == before


@pytest.mark.django_db
def test_inside_a_transaction_a_foreign_keys_index_goes_both_ways():
    before = on_alerts_notification()

    run(without_its_index())
    assert len(on_alerts_notification()) == 1

    run(without_its_index(), backwards=True)
    assert on_alerts_notification() == before
