from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from django_tenants.signals import schema_pre_migration

from core.db import lock_not_granted, time_out_lock_waits
from orgs import services, template

MIGRATE_LOCK_TIMEOUT_MS = 5000


def time_out_migration_lock_waits(
    *, connection: BaseDatabaseWrapper, **kwargs: Any
) -> None:
    """A connection_created receiver: Django passes the new connection by name."""
    time_out_lock_waits(connection, MIGRATE_LOCK_TIMEOUT_MS, transaction_only=False)


class Command(BaseCommand):
    help = (
        "Migrate public, then the template new organizations are cloned from, then "
        "every organization, oldest first. Stops at the first schema that fails, "
        f"or that waits more than {MIGRATE_LOCK_TIMEOUT_MS} ms for a lock."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--no-input", action="store_false", dest="interactive")

    def handle(self, *args: Any, **options: Any) -> None:
        if services.has_tables_from_before_organizations():
            raise CommandError(
                "This database is from before organizations (public.monitors exists): "
                "migrating it would leave its monitors and accounts outside every "
                "organization. migrate_all changed nothing. Keep v0.1.0 on it, or recreate "
                "it (README, Releases, First install, or upgrading from v0.1.0)."
            )
        verbosity = options["verbosity"]
        interactive = options["interactive"]
        started: list[str] = []
        # Filled once public is migrated: before, the table may lack public_id.
        named: dict[str, str] = {}

        def note(schema_name: str, **kwargs: Any) -> None:
            started.append(schema_name)
            if schema_name in named and verbosity:
                self.stdout.write(f"{schema_name}: {named[schema_name]}")

        schema_pre_migration.connect(note, weak=False)
        connection_created.connect(time_out_migration_lock_waits, weak=False)
        if connection.connection is not None:
            time_out_migration_lock_waits(connection=connection)
        try:
            call_command(
                "migrate_schemas",
                shared=True,
                interactive=interactive,
                verbosity=verbosity,
            )
            named.update(
                (org.schema_name, f"{org.slug} ({org.public_id})")
                for org in services.active_tenants()
            )
            started.append(template.TEMPLATE_SCHEMA)  # its CREATE SCHEMA comes first
            template.migrate_template(verbosity=verbosity)
            call_command(
                "migrate_schemas",
                tenant=True,
                interactive=interactive,
                verbosity=verbosity,
            )
        except Exception as exc:
            failed = started[-1] if started else "public"
            if failed in named:
                failed = f"{failed}, {named[failed]},"
            problem = (
                f"a lock was not granted within {MIGRATE_LOCK_TIMEOUT_MS} ms (a "
                "backup or a long transaction holds the table); run it again once "
                "that is over"
                if lock_not_granted(exc)
                else str(exc)
            )
            raise CommandError(
                f"Migrating {failed} failed; the schemas after it were not migrated: "
                f"{problem}"
            ) from exc
        finally:
            schema_pre_migration.disconnect(note)
            connection_created.disconnect(time_out_migration_lock_waits)
            # A failed migration can leave the connection open: called in-process
            # (tests, a shell), it must not keep the setting.
            if connection.connection is not None and not connection.in_atomic_block:
                with connection.cursor() as cursor:
                    cursor.execute("RESET lock_timeout")
