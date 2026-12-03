"""What migrate_all checks in every organization before it migrates any schema
(docs/adr/0036, amended 2026-12-02)."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from django.db import DatabaseError, connection
from django.db.backends.utils import CursorWrapper

from .errors import PreflightFailed
from .template import _compose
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
class Report:
    organizations: int
    refusals: list[Refusal]


def run(checks: Iterable[Check]) -> Report:
    """An organization whose schema is missing is left to migrate_all, which names it
    when it fails there."""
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
            raise PreflightFailed(slug) from exc
    return Report(organizations, refusals)


def _due(checks: list[Check], applied: set[tuple[str, str]]) -> list[Check]:
    """Those whose migration is not applied, in a schema that has its app's tables:
    before the app's first migration, it has none."""
    apps = {app for app, _ in applied}
    return [
        check
        for check in checks
        if check.migration not in applied and check.migration[0] in apps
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
