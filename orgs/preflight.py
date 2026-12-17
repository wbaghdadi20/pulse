"""What migrate_all checks in every organization before it migrates any schema
(docs/adr/0036, amended 2026-12-02), and which planned stops are due (docs/adr/0041)."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from django.db import DatabaseError, connection
from django.db.backends.utils import CursorWrapper

from .errors import PreflightFailed
from .template import TEMPLATE_SCHEMA, _compose, _tenant_app_labels
from .tenancy import PUBLIC_SCHEMA, in_schema


@dataclass(frozen=True)
class Check:
    """`find` gets a cursor in one organization's schema and answers the id of each
    monitor there that `migration` refuses. It is asked only where `migration` is
    not applied yet, so it reads the columns in plain SQL as they are before it:
    the models already describe them as they are after."""

    migration: tuple[str, str]
    problem: str
    find: Callable[[CursorWrapper], list[int]]


@dataclass(frozen=True)
class Refusal:
    organization: str
    monitor: int
    problem: str

    def __str__(self) -> str:
        return f"{self.organization}, monitor {self.monitor}: {self.problem}"


@dataclass(frozen=True)
class PlannedStop:
    """A migration that does not work with the previous release: it runs only with
    every process stopped (README, Releases, A planned stop)."""

    migration: tuple[str, str]
    reason: str

    def __str__(self) -> str:
        app, name = self.migration
        return f"{app}.{name}: {self.reason}"


@dataclass(frozen=True)
class Report:
    organizations: int
    refusals: list[Refusal]


def run(checks: Iterable[Check]) -> Report:
    """An organization whose schema is missing is left to migrate_all, which names it
    when it fails there; so is one whose schema the purge drops while it is read."""
    checks = list(checks)
    organizations = 0
    refusals: list[Refusal] = []
    for schema, slug in _organizations():
        try:
            applied = _applied_migrations(schema)
            if applied is None:
                continue
            organizations += 1
            for check in _due(checks, applied):
                with in_schema(schema), connection.cursor() as cursor:
                    found = check.find(cursor)
                refusals += [Refusal(slug, pk, check.problem) for pk in found]
        except DatabaseError as exc:
            if _dropped(schema):
                continue
            raise PreflightFailed(slug) from exc
    return Report(organizations, refusals)


def due(stops: Iterable[PlannedStop]) -> list[PlannedStop]:
    """Those not applied yet in a schema that has their app's tables: public for a
    shared app, the template or an organization for a tenant app."""
    stops = list(stops)
    pending = list(stops)
    if not pending:
        return []
    tenant = _tenant_app_labels()
    schemas = [
        (PUBLIC_SCHEMA, PUBLIC_SCHEMA),
        (TEMPLATE_SCHEMA, TEMPLATE_SCHEMA),
        *_organizations(),
    ]
    found: list[PlannedStop] = []
    for schema, name in schemas:
        try:
            applied = _applied_migrations(schema)
        except DatabaseError as exc:
            if _dropped(schema):
                continue
            raise PreflightFailed(name) from exc
        if applied is None:
            continue
        here = [
            stop
            for stop in pending
            if (stop.migration[0] in tenant) == (schema != PUBLIC_SCHEMA)
        ]
        for stop in _due(here, applied):
            found.append(stop)
            pending.remove(stop)
    return [stop for stop in stops if stop in found]


def _due[T: (Check, PlannedStop)](
    items: list[T], applied: set[tuple[str, str]]
) -> list[T]:
    """Those whose migration is not applied, in a schema that has its app's tables:
    before the app's first migration, it has none."""
    apps = {app for app, _ in applied}
    return [
        item
        for item in items
        if item.migration not in applied and item.migration[0] in apps
    ]


def _organizations() -> list[tuple[str, str]]:
    """(schema, slug) of each organization. Not through the model: public may lack
    its newest columns, or, before the first migration, the table itself."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.organizations')")
        if cursor.fetchone() == (None,):
            return []
        cursor.execute(
            "SELECT schema_name, slug FROM public.organizations"
            " WHERE schema_name <> %s ORDER BY id",
            [PUBLIC_SCHEMA],
        )
        return list(cursor.fetchall())


def _dropped(schema: str) -> bool:
    """Whether the schema is gone now: a purge dropped it while it was read."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace(%s) IS NULL", [schema])
        gone: bool = cursor.fetchone()[0]
    return gone


def _applied_migrations(schema: str) -> set[tuple[str, str]] | None:
    """(app, name) of the migrations applied in the schema; None if it has no record
    of any, being missing or never migrated."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT to_regclass(%s)", [_compose("{}.django_migrations", schema)]
        )
        if cursor.fetchone() == (None,):
            return None
        cursor.execute(_compose("SELECT app, name FROM {}.django_migrations", schema))
        return set(cursor.fetchall())
