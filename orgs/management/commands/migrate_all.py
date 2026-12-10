from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from django_tenants.signals import schema_pre_migration

from core.db import lock_not_granted, other_sessions, time_out_lock_waits
from monitors.preflight import CREDENTIALS_IN_URLS, EXPECTED_STATUS_OUT_OF_RANGE
from orgs import preflight, services, template
from orgs.errors import PreflightFailed
from orgs.preflight import PlannedStop, Refusal

MIGRATE_LOCK_TIMEOUT_MS = 5000
# A migration that refuses rows brings its check here (orgs/preflight.py).
PREFLIGHT_CHECKS = (CREDENTIALS_IN_URLS, EXPECTED_STATUS_OUT_OF_RANGE)
# A migration that does not work with the previous release, with why (docs/adr/0041).
PLANNED_STOPS: tuple[PlannedStop, ...] = ()


def time_out_migration_lock_waits(
    *, connection: BaseDatabaseWrapper, **kwargs: Any
) -> None:
    """A connection_created receiver: Django passes the new connection by name."""
    time_out_lock_waits(connection, MIGRATE_LOCK_TIMEOUT_MS, transaction_only=False)


class Command(BaseCommand):
    help = (
        "Migrate public, then the template new organizations are cloned from, then "
        "every organization, oldest first, once no organization holds what a "
        "migration would refuse. Stops at the first schema that fails, or that "
        f"waits more than {MIGRATE_LOCK_TIMEOUT_MS} ms for a lock."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--no-input", action="store_false", dest="interactive")
        parser.add_argument(
            "--preflight",
            action="store_true",
            help="Only look for what a migration would refuse, in every "
            "organization, and migrate nothing: run it with the new code before it "
            "starts.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if services.has_tables_from_before_organizations():
            raise CommandError(
                "This database is from before organizations (public.monitors exists): "
                "migrating it would leave its monitors and accounts outside every "
                "organization. migrate_all changed nothing. Keep v0.1.0 on it, or recreate "
                "it (README, Releases, First install, or upgrading from v0.1.0)."
            )
        verbosity = options["verbosity"]
        connection_created.connect(time_out_migration_lock_waits, weak=False)
        if connection.connection is not None:
            time_out_migration_lock_waits(connection=connection)
        try:
            self.run_preflight(verbosity, alone=options["preflight"])
            if not options["preflight"]:
                self.migrate_every_schema(verbosity, options["interactive"])
        finally:
            connection_created.disconnect(time_out_migration_lock_waits)
            # A failed migration can leave the connection open: called in-process
            # (tests, a shell), it must not keep the setting.
            if connection.connection is not None and not connection.in_atomic_block:
                with connection.cursor() as cursor:
                    cursor.execute("RESET lock_timeout")

    def run_preflight(self, verbosity: int, *, alone: bool) -> None:
        try:
            report = preflight.run(PREFLIGHT_CHECKS)
            due = [] if report.refusals else preflight.due(PLANNED_STOPS)
        except PreflightFailed as exc:
            problem = problem_of(
                exc.__cause__, holder="a migration or a schema being dropped"
            )
            raise CommandError(
                f"The preflight failed in {exc.organization}; migrate_all changed "
                f"nothing: {problem}"
            ) from exc
        if report.refusals:
            raise CommandError(refusal_message(report.refusals, migrating=not alone))
        if due:
            others = [] if alone else other_sessions()
            if alone or others:
                raise CommandError(planned_stop_message(due, others))
            for stop in due:
                self.stdout.write(f"Planned stop: {stop}")
        if verbosity or alone:
            organizations = plural(report.organizations, "organization")
            self.stdout.write(f"Nothing to refuse in {organizations}.")

    def migrate_every_schema(self, verbosity: int, interactive: bool) -> None:
        started: list[str] = []
        # Filled once public is migrated: before, the table may lack public_id.
        named: dict[str, str] = {}

        def note(schema_name: str, **kwargs: Any) -> None:
            started.append(schema_name)
            if schema_name in named and verbosity:
                self.stdout.write(f"{schema_name}: {named[schema_name]}")

        schema_pre_migration.connect(note, weak=False)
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
            raise CommandError(
                f"Migrating {failed} failed; the schemas after it were not migrated: "
                f"{problem_of(exc, holder='a backup or a long transaction')}"
            ) from exc
        finally:
            schema_pre_migration.disconnect(note)


def problem_of(exc: BaseException | None, *, holder: str) -> str:
    if exc is not None and lock_not_granted(exc):
        return (
            f"a lock was not granted within {MIGRATE_LOCK_TIMEOUT_MS} ms ({holder} "
            "holds the table); run it again once that is over"
        )
    return str(exc)


def refusal_message(refusals: list[Refusal], *, migrating: bool) -> str:
    outcome = "changed nothing" if migrating else "would migrate nothing"
    monitors = len({(refusal.organization, refusal.monitor) for refusal in refusals})
    return "\n".join(
        [
            f"migrate_all {outcome}: this version refuses "
            f"{plural(monitors, 'monitor')}. Change or delete each with the "
            "version that is running, then run it again (README, Troubleshooting):",
            *(f"  {refusal}" for refusal in refusals),
        ]
    )


def planned_stop_message(due: list[PlannedStop], others: list[str]) -> str:
    """With no other session: what the preflight says. With some: why migrate_all
    did not start."""
    if others:
        first = (
            "migrate_all changed nothing: this version needs a planned stop (README, "
            f"Releases, A planned stop), and {', '.join(others)} connected to this "
            "database. Stop api, worker and beat first:"
        )
    else:
        first = (
            "migrate_all would migrate nothing: this version needs a planned stop "
            "(README, Releases, A planned stop):"
        )
    return "\n".join([first, *(f"  {stop}" for stop in due)])


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
