from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from django_tenants.signals import schema_pre_migration
from psycopg import errors

from orgs import services

# A migration waiting for a lock (behind a backup's pg_dump, which holds every
# table) would queue every query on that table behind it: it gives up instead.
MIGRATE_LOCK_TIMEOUT_MS = 5000


def bound_lock_waits(connection: BaseDatabaseWrapper, **kwargs: Any) -> None:
    """For the whole session, every connection the command opens included."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('lock_timeout', %s, false)",
            [f"{MIGRATE_LOCK_TIMEOUT_MS}ms"],
        )


def lock_not_granted(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, errors.LockNotAvailable):
            return True
        cause = cause.__cause__
    return False


class Command(BaseCommand):
    help = (
        "Migrate public, then the template new organizations are cloned from, then "
        "every organization, oldest first. Stops at the first schema that fails, "
        f"or that waits more than {MIGRATE_LOCK_TIMEOUT_MS} ms for a lock."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--no-input", action="store_false", dest="interactive")

    def handle(self, *args: Any, **options: Any) -> None:
        verbosity = options["verbosity"]
        interactive = options["interactive"]
        started: list[str] = []

        def note(schema_name: str, **kwargs: Any) -> None:
            started.append(schema_name)

        schema_pre_migration.connect(note, weak=False)
        connection_created.connect(bound_lock_waits, weak=False)
        if connection.connection is not None:
            bound_lock_waits(connection)
        try:
            call_command(
                "migrate_schemas",
                shared=True,
                interactive=interactive,
                verbosity=verbosity,
            )
            started.append(services.TEMPLATE_SCHEMA)  # its CREATE SCHEMA comes first
            services.migrate_template(verbosity=verbosity)
            call_command(
                "migrate_schemas",
                tenant=True,
                interactive=interactive,
                verbosity=verbosity,
            )
        except Exception as exc:
            failed = started[-1] if started else "public"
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
            connection_created.disconnect(bound_lock_waits)
            # A failed migration can leave the connection open: called in-process
            # (tests, a shell), it must not keep the setting.
            if connection.connection is not None and not connection.in_atomic_block:
                with connection.cursor() as cursor:
                    cursor.execute("RESET lock_timeout")
