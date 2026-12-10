"""apikeys 0001 in every organization and the template, both ways."""

import pytest
from django.core.management import call_command
from django.db import connection

from apikeys.models import API_KEY_TEAM_FOREIGN_KEY, ApiKey
from orgs import template
from orgs.template import TEMPLATE_SCHEMA

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


def has_table(schema: str, table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{schema}.{table}"])
        return bool(cursor.fetchone() != (None,))


def test_the_table_undoes_and_applies_again(acme, globex):
    schemas = [acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA]

    for schema in schemas:
        call_command(
            "migrate_schemas", "apikeys", "zero", schema_name=schema, verbosity=0
        )

    assert not any(has_table(schema, "api_keys") for schema in schemas)
    assert not template.template_is_current()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(has_table(schema, "api_keys") for schema in schemas)
    assert template.template_is_current()


def test_the_team_foreign_key_has_the_name_the_code_maps():
    with connection.schema_editor() as editor:
        djangos = editor._create_index_name(  # type: ignore[attr-defined]
            ApiKey._meta.db_table, ["team_id"], suffix="_fk_teams_id"
        )

    assert djangos == API_KEY_TEAM_FOREIGN_KEY
