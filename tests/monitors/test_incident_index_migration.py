"""monitors 0046 on two organizations and the template: the index of a monitor's incidents
undoes and applies again (docs/adr/0011)."""

import pytest
from django.core.management import call_command
from django.db import connection

from orgs.template import TEMPLATE_SCHEMA, template_is_current

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0045_coverage_line")


def indexed(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = %s"
            " AND indexname = 'ix_incident_monitor_id'"
            " AND indexdef LIKE '%%(monitor_id, id)'",
            [schema],
        )
        ((found,),) = cursor.fetchall()
    return bool(found)


def test_each_organization_and_the_template_get_the_index_and_can_lose_it(acme, globex):
    schemas = [acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA]
    assert all(map(indexed, schemas))

    for schema in schemas:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
    assert not any(map(indexed, schemas))

    call_command("migrate_all", "--no-input", verbosity=0)
    assert all(map(indexed, schemas))
    assert template_is_current()
