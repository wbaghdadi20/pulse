"""Index operations for migrations that must not block inserts.

They build and drop CONCURRENTLY, as a non-atomic migration lets them. A run
stopped part-way is run again without help: a build that failed leaves an invalid
index of its name behind (migrate_all's lock timeout, waiting behind a backup's
snapshot, is one way), which is dropped and built again; an index already built
is kept. Drops already skip an index that is gone. No constraint is touched.

Postgres refuses CONCURRENTLY inside a transaction. In a non-atomic migration
that runs inside one anyway, a test migrating back and forth inside its own,
where nothing else writes, they build and drop plainly. An atomic migration is
refused, as Django's own operations refuse it.
"""

from typing import Any

from django.contrib.postgres import operations as postgres
from django.db import NotSupportedError
from django.db.migrations.operations import AddIndex, AlterField, RemoveIndex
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


class RemoveForeignKeyIndexConcurrently(AlterField):
    """AlterField to a foreign key with db_index=False, for the index alone. Django's
    own also drops the foreign key and adds it again: each a commit of its own here,
    so a run stopped between them would lose the key, and the next would not see it."""

    atomic = False

    def database_forwards(
        self, app_label: str, schema_editor: Any, from_state: Any, to_state: Any
    ) -> None:
        model, field = self.altered(app_label, from_state)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        _, wanted = self.altered(app_label, to_state)
        if but_for_its_index(field) != but_for_its_index(wanted):
            raise ValueError(
                f"{self.model_name}.{self.name} changes in more than db_index, which "
                "RemoveForeignKeyIndexConcurrently does not do: use AlterField in an "
                "atomic migration for the rest"
            )
        concurrently = self.concurrently(schema_editor)
        for name in schema_editor._constraint_names(
            model,
            [field.column],
            index=True,
            unique=False,
            exclude={index.name for index in model._meta.indexes},
        ):
            schema_editor.execute(
                f"DROP INDEX {concurrently} IF EXISTS {schema_editor.quote_name(name)}"
            )

    def database_backwards(
        self, app_label: str, schema_editor: Any, from_state: Any, to_state: Any
    ) -> None:
        model, field = self.altered(app_label, to_state)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        name = schema_editor._create_index_name(model._meta.db_table, [field.column])
        concurrently = bool(self.concurrently(schema_editor))
        if concurrently and built(schema_editor, name):
            return
        schema_editor.execute(
            schema_editor._create_index_sql(
                model, fields=[field], name=name, concurrently=concurrently
            )
        )

    def altered(self, app_label: str, indexed: Any) -> tuple[Any, Any]:
        """The model and its foreign key, in the state that has the index."""
        model = indexed.apps.get_model(app_label, self.model_name)
        return model, model._meta.get_field(self.name)

    def concurrently(self, schema_editor: Any) -> str:
        if inside_a_transaction_around_it(schema_editor):
            return ""
        if schema_editor.connection.in_atomic_block:
            raise NotSupportedError(
                "RemoveForeignKeyIndexConcurrently needs atomic = False on the migration"
            )
        return "CONCURRENTLY"

    def describe(self) -> str:
        return f"Drop the index of foreign key {self.name} on {self.model_name}"


def but_for_its_index(field: Any) -> tuple[str, list[Any], dict[str, Any]]:
    _, path, args, options = field.deconstruct()
    return path, args, {k: v for k, v in options.items() if k != "db_index"}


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
