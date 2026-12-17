"""public holds no table of a tenant app (docs/adr/0059). Postgres skips a schema of
search_path that does not exist, so a statement run in a dropped organization's
schema would read and write public's table of that name instead of failing."""

from collections.abc import Sequence
from typing import Any

from django.apps import AppConfig, apps
from django.core.checks import CheckMessage, Error, Tags, Warning, register
from django.db import DatabaseError, connection

from core.startup import DATABASE_TAG

from .template import _tenant_app_labels


def tenant_tables() -> list[str]:
    """Every table of the tenant apps' models, many-to-many tables included."""
    return sorted(
        {
            model._meta.db_table
            for label in _tenant_app_labels()
            for model in apps.get_app_config(label).get_models(
                include_auto_created=True
            )
        }
    )


def tenant_tables_in_public() -> list[str]:
    """Tables, views and their kin: any of them would answer an unqualified name."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname FROM pg_class"
            " WHERE relnamespace = 'public'::regnamespace AND relname = ANY(%s)"
            " AND relkind IN ('r', 'p', 'v', 'm', 'f') ORDER BY relname",
            [tenant_tables()],
        )
        return [name for (name,) in cursor.fetchall()]


@register(Tags.database, DATABASE_TAG)
def check_public_tables(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: Any,
) -> list[CheckMessage]:
    if not databases or "default" not in databases:
        return []
    try:
        found = tenant_tables_in_public()
    except DatabaseError:
        return [
            Warning(
                "public was not checked for tenant tables: the database did not "
                "answer.",
                id="pulse.W005",
            )
        ]
    return [
        Error(
            f"public.{name} has the name of a tenant app's table: a statement in a "
            "dropped organization's schema would use it.",
            hint=f"Find out how it got there, then drop or rename public.{name}.",
            id="pulse.E042",
        )
        for name in found
    ]
