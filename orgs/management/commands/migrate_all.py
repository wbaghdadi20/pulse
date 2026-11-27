from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django_tenants.signals import schema_pre_migration

from orgs import services


class Command(BaseCommand):
    help = (
        "Migrate public, then the template new organizations are cloned from, then "
        "every organization, oldest first. Stops at the first schema that fails."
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
            if failed in named:
                failed = f"{failed}, {named[failed]},"
            raise CommandError(
                f"Migrating {failed} failed; the schemas after it were not migrated: {exc}"
            ) from exc
        finally:
            schema_pre_migration.disconnect(note)
