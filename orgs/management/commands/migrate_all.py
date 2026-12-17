import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from django_tenants.signals import schema_migrated, schema_pre_migration

from core.db import lock_not_granted, other_sessions, time_out_lock_waits
from monitors.preflight import CREDENTIALS_IN_URLS, EXPECTED_STATUS_OUT_OF_RANGE
from orgs import preflight, releases, services, template
from orgs.errors import PreflightFailed
from orgs.models import Organization
from orgs.preflight import PlannedStop, Refusal
from orgs.purge import ORGANIZATION_LOCK

log = logging.getLogger(__name__)

MIGRATE_LOCK_TIMEOUT_MS = 5000
# Held by a run from the template to its last mark in schema_releases.
MIGRATE_ALL_LOCK = 7_011_986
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
        if oldest := releases.skipped():
            first = releases.PREVIOUS_RELEASE
            raise CommandError(
                f"A schema of this database holds release {oldest}'s migrations at "
                f"most, and {releases.RELEASE} was proven against {first} only: "
                f"install {first} first, or run it again if it stopped partway "
                "(README, Releases, Running one). migrate_all changed nothing."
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
        named: dict[str, tuple[str, str]] = {}
        lock: RunLock | None = None

        def note(schema_name: str, **kwargs: Any) -> None:
            releases.started(schema_name)
            if schema_name in named and verbosity:
                slug, public_id = named[schema_name]
                self.stdout.write(f"{schema_name}: {slug} ({public_id})")

        def done(schema_name: str, **kwargs: Any) -> None:
            if lock is not None:
                lock.still_held()
            releases.finished(schema_name)

        schema_pre_migration.connect(note, weak=False)
        schema_migrated.connect(done, weak=False)
        run = ExitStack()
        try:
            call_command(
                "migrate_schemas",
                shared=True,
                interactive=interactive,
                verbosity=verbosity,
            )
            # Not before public: orgs.0006 refuses while any other client is connected.
            lock = run.enter_context(one_run_at_a_time())
            started.append(template.TEMPLATE_SCHEMA)
            template.migrate_template(verbosity=verbosity)
            # After the template: an organization cloned since is as new as it.
            organizations = list(
                Organization.objects.any_state()
                .order_by("id")
                .only("schema_name", "slug", "public_id")
            )
            named.update(
                (org.schema_name, (org.slug or "", str(org.public_id)))
                for org in organizations
            )
            for org in organizations:
                started.append(org.schema_name)
                with lock.organization(org.pk):
                    self.migrate_organization(org, verbosity, interactive)
        except AnotherRun:
            raise
        except Exception as exc:
            failed = started[-1] if started else "public"
            # An organization by its slug and public id, as on every line.
            where = (
                {"organization": named[failed][0], "organization_id": named[failed][1]}
                if failed in named
                else {"schema": failed}
            )
            log.error(
                "schema not migrated", extra={**where, "error": type(exc).__name__}
            )
            if failed in named:
                failed = f"{failed}, {named[failed][0]} ({named[failed][1]}),"
            raise CommandError(
                f"Migrating {failed} failed; the schemas after it were not migrated: "
                f"{problem_of(exc, holder='a backup, the purge or a long transaction')}"
            ) from exc
        else:
            # Outside the handler above: no schema failed.
            if lock is not None:
                lock.still_held(after_every_schema=True)
        finally:
            run.close()
            schema_pre_migration.disconnect(note)
            schema_migrated.disconnect(done)

    def migrate_organization(
        self, org: Organization, verbosity: int, interactive: bool
    ) -> None:
        """A deleted organization is migrated while it can be restored; once its
        schema is purged, the row it keeps is skipped (docs/adr/0061), as is one
        dropped unclaimed (docs/adr/0049). Read under the organization's lock: a
        purge or a drop that committed meanwhile is seen."""
        if not Organization.objects.any_state().filter(pk=org.pk).exists():
            self.stdout.write(
                f"{org.schema_name}: {org} not migrated: dropped meanwhile"
            )
            return
        if releases.is_purged(org.schema_name):
            log.warning(
                "schema_missing_not_migrated",
                extra={
                    "organization": org.slug or "",
                    "organization_id": str(org.public_id),
                },
            )
            self.stdout.write(
                f"{org.schema_name}: {org} not migrated: "
                "deleted, and its schema no longer exists"
            )
            return
        if not has_schema(org.schema_name):
            releases.started(org.schema_name)  # left migrating, as any failure
            raise CommandError(f"its schema {org.schema_name} does not exist")
        call_command(
            "migrate_schemas",
            tenant=True,
            schema_name=org.schema_name,
            interactive=interactive,
            verbosity=verbosity,
        )


def has_schema(name: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace(%s) IS NOT NULL", [name])
        found: bool = cursor.fetchone()[0]
    return found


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
            "database. Stop api, worker, deliveries, scheduler and beat first:"
        )
    else:
        first = (
            "migrate_all would migrate nothing: this version needs a planned stop "
            "(README, Releases, A planned stop):"
        )
    return "\n".join([first, *(f"  {stop}" for stop in due)])


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


class AnotherRun(CommandError):
    pass


class RunLock:
    def __init__(self, holder: BaseDatabaseWrapper) -> None:
        self.holder = holder

    @contextmanager
    def organization(self, pk: int) -> Iterator[None]:
        """Held while its schema is migrated: the purge leaves a locked organization
        to its next run, and never drops a schema under a migration, whose next
        statement would create tenant tables in public (docs/adr/0059)."""
        with self.holder.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s, %s)", [ORGANIZATION_LOCK, pk])
        try:
            yield
        finally:
            # A session that ended has let it go already.
            with suppress(DatabaseError), self.holder.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s, %s)", [ORGANIZATION_LOCK, pk]
                )

    def still_held(self, *, after_every_schema: bool = False) -> None:
        """Before each `ready`, and at the end: a session ended by hand would let a
        second run in."""
        try:
            with self.holder.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                    " AND pid = pg_backend_pid() AND classid = 0 AND objid = %s"
                    " AND objsubid = 1 AND granted",
                    [MIGRATE_ALL_LOCK],
                )
                (held,) = cursor.fetchone()
        except DatabaseError:
            held = 0
        if not held and after_every_schema:
            raise CommandError(
                "This run lost its lock after every schema was migrated and marked "
                "ready, so another run may have started since: run make releases to "
                "see that every schema is ready."
            )
        if not held:
            raise CommandError(
                "This run's lock was lost (its database session ended), so another "
                "run may have started: it marks nothing more ready. Run make migrate "
                "again once no other runs; it finishes what is left."
            )


@contextmanager
def one_run_at_a_time() -> Iterator[RunLock]:
    """On a connection of its own: migrate_schemas closes the command's after each
    schema, which would let a second run in before this one marks it."""
    holder = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        with holder.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [MIGRATE_ALL_LOCK])
            (granted,) = cursor.fetchone()
        if not granted:
            raise AnotherRun(
                "Another migrate_all is running on this database; this one stopped "
                "after public, before the template and the organizations. Let it "
                "finish, then run make migrate again if it failed."
            )
        yield RunLock(holder)
    finally:
        holder.close()
