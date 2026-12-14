"""Which release last migrated each schema, and the newest one that ever did, written
by migrate_all, read by a clone and by `manage.py schema_releases` (docs/adr/0041).
Plain SQL on public.schema_releases: it runs from whatever schema the connection is
in, and before public's migration has created the table."""

from dataclasses import dataclass

from django.conf import settings
from django.db import connection, transaction
from packaging.version import Version

# The code's own release: what /docs shows and what the release tag names.
RELEASE = str(settings.SPECTACULAR_SETTINGS["VERSION"])
# The release CI proved this code's migrations against: set with each version bump,
# checked by the compat job (README, Releases, Cutting one).
PREVIOUS_RELEASE = "0.2.0"
TABLE = "public.schema_releases"
TEMPLATE_SCHEMA: str = settings.TENANT_BASE_SCHEMA


@dataclass(frozen=True)
class Recorded:
    # The release whose migrate_all last finished the schema; a rollback's included.
    release: str
    # The newest release that migrated it: its migrations are all there.
    newest_release: str
    # The release that ran before newest_release first did: CI proved newest's
    # migrations against it.
    base_release: str
    state: str

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def runs_on(self, release: str) -> bool:
        """Whether code at that release was proven to run on this schema."""
        return release in (self.newest_release, self.base_release)


def started(schema: str) -> None:
    """Before a schema is migrated, committed at once: a run that dies leaves it
    `migrating`, and a clone refuses the template until a run finishes."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [TABLE])
        if cursor.fetchone() == (None,):
            return  # public's first run under this release creates it
        cursor.execute(
            "INSERT INTO public.schema_releases (schema_name, state) VALUES (%s, 'migrating')"
            " ON CONFLICT (schema_name) DO UPDATE"
            " SET state = 'migrating', updated_at = now()",
            [schema],
        )


def finished(schema: str) -> None:
    """Once every migration of the schema is applied."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT release, newest_release, base_release FROM public.schema_releases"
            " WHERE schema_name = %s FOR UPDATE",
            [schema],
        )
        last, newest, base = cursor.fetchone() or ("", "", "")
        if not newest or Version(RELEASE) > Version(newest):
            newest, base = RELEASE, last if last != RELEASE else base
        cursor.execute(
            "INSERT INTO public.schema_releases"
            " (schema_name, release, newest_release, base_release, state)"
            " VALUES (%s, %s, %s, %s, 'ready')"
            " ON CONFLICT (schema_name) DO UPDATE SET release = EXCLUDED.release,"
            " newest_release = EXCLUDED.newest_release,"
            " base_release = EXCLUDED.base_release, state = 'ready', updated_at = now()",
            [schema, RELEASE, newest, base],
        )


def oldest_held() -> str | None:
    """The oldest release among the newest each schema was fully migrated by: a run
    that stopped partway leaves the schemas after it at the release before."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [TABLE])
        if cursor.fetchone() == (None,):
            return None
    held = [
        recorded.newest_release
        for _, _, recorded in every_schema()
        if recorded is not None and recorded.newest_release
    ]
    return min(held, key=Version) if held else None


def skipped() -> str | None:
    """That oldest release, when it is older than the one this code was proven
    against: then this release would skip one."""
    oldest = oldest_held()
    if oldest and Version(oldest) < Version(PREVIOUS_RELEASE):
        return oldest
    return None


def recorded(schema: str) -> Recorded | None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [TABLE])
        if cursor.fetchone() == (None,):
            return None
        cursor.execute(
            "SELECT release, newest_release, base_release, state"
            " FROM public.schema_releases WHERE schema_name = %s",
            [schema],
        )
        row = cursor.fetchone()
    return Recorded(*row) if row else None


def cloned(schema: str, source: str) -> None:
    """A clone holds what its source held: its releases, as of the same run."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO public.schema_releases"
            " (schema_name, release, newest_release, base_release, state)"
            " SELECT %s, release, newest_release, base_release, state"
            " FROM public.schema_releases WHERE schema_name = %s"
            " ON CONFLICT (schema_name) DO NOTHING",
            [schema, source],
        )


def every_schema() -> list[tuple[str, str, Recorded | None]]:
    """(schema, name, what is recorded) for public, the template and every
    organization, oldest first."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT schema_name, slug FROM public.organizations"
            " WHERE schema_name <> 'public' ORDER BY id"
        )
        organizations = list(cursor.fetchall())
    schemas = [("public", "public"), (TEMPLATE_SCHEMA, "template"), *organizations]
    return [(schema, name, recorded(schema)) for schema, name in schemas]
