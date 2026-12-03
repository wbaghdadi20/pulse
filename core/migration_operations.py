"""Index operations for migrations that must not block inserts.

They build and drop CONCURRENTLY, as a non-atomic migration lets them. A run
stopped part-way is run again without help: a build that failed leaves an invalid
index of its name behind (migrate_all's lock timeout, waiting behind a backup's
snapshot, is one way), which is dropped and built again; an index already built
is kept. Drops already skip an index that is gone.

Postgres refuses CONCURRENTLY inside a transaction. In a non-atomic migration
that runs inside one anyway, a test migrating back and forth inside its own,
where nothing else writes, they build and drop plainly. An atomic migration is
refused, as Django's own operations refuse it.
"""

from typing import Any

from django.contrib.postgres import operations as postgres
from django.db.migrations.operations import AddIndex, RemoveIndex
from psycopg import sql


class AddIndexConcurrently(postgres.AddIndexConcurrently):
    def database_forwards(
        self, app_label: str, schema_editor: Any, *states: Any
    ) -> None:
        if inside_a_transaction_around_it(schema_editor):
            AddIndex.database_forwards(self, app_label, schema_editor, *states)
            return
        self._ensure_not_in_transaction(schema_editor)
        if not built(schema_editor, self.index.name):
            super().database_forwards(app_label, schema_editor, *states)

    def database_backwards(
        self, app_label: str, schema_editor: Any, *states: Any
    ) -> None:
        if inside_a_transaction_around_it(schema_editor):
            AddIndex.database_backwards(self, app_label, schema_editor, *states)
            return
        super().database_backwards(app_label, schema_editor, *states)


class RemoveIndexConcurrently(postgres.RemoveIndexConcurrently):
    def database_forwards(
        self, app_label: str, schema_editor: Any, *states: Any
    ) -> None:
        if inside_a_transaction_around_it(schema_editor):
            RemoveIndex.database_forwards(self, app_label, schema_editor, *states)
            return
        super().database_forwards(app_label, schema_editor, *states)

    def database_backwards(
        self, app_label: str, schema_editor: Any, *states: Any
    ) -> None:
        if inside_a_transaction_around_it(schema_editor):
            RemoveIndex.database_backwards(self, app_label, schema_editor, *states)
            return
        self._ensure_not_in_transaction(schema_editor)
        if not built(schema_editor, self.name):
            super().database_backwards(app_label, schema_editor, *states)


def inside_a_transaction_around_it(schema_editor: Any) -> bool:
    return bool(
        schema_editor.connection.in_atomic_block and not schema_editor.atomic_migration
    )


def built(schema_editor: Any, name: str) -> bool:
    """Whether a valid index of this name is there already; an invalid one, left
    by a build that failed, is dropped. to_regclass looks where DROP INDEX would:
    in the search path, so in the schema being migrated."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)",
            [sql.Identifier(name).as_string()],
        )
        found = cursor.fetchone()
        if found is None:
            return False
        if not found[0]:
            cursor.execute(
                sql.SQL("DROP INDEX CONCURRENTLY {}")
                .format(sql.Identifier(name))
                .as_string()
            )
        return bool(found[0])
