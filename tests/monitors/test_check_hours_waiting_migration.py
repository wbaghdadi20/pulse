"""monitors 0044 on two organizations and the template: the index of the hours without a
time undoes and applies again, and answers what every read asks (docs/adr/0065)."""

import pytest
from django.core.management import call_command
from django.db import connection

from monitors.models import CheckHour
from orgs.template import TEMPLATE_SCHEMA, template_is_current

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("monitors", "0043_folded_hours")


def indexed(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = %s"
            " AND indexname = 'ix_check_hour_waiting'"
            " AND indexdef LIKE '%%(hour) WHERE (judged_ms IS NULL)'",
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


def test_the_oldest_waiting_hour_is_found_in_the_index(acme):
    with acme, connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        waiting = CheckHour.objects.filter(judged_ms__isnull=True).order_by("hour")
        plan = waiting.values("hour")[:1].explain()

    assert "ix_check_hour_waiting" in plan
