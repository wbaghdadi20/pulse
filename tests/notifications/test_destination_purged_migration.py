"""notifications 0007 in two organizations and the template: an emptied
destination is admitted, the migration undoes while none exists, refuses to undo
while one does, and applies again."""

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection

from core.db import database_clock
from notifications.models import Destination
from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import create_destination

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("notifications", "0006_content_purged_checks")

CONSTRAINTS = """
SELECT array_agg(conname::text ORDER BY conname) FROM pg_constraint
WHERE conrelid = to_regclass(%(schema)s || '.destinations')
  AND conname IN ('ck_destination_credentials', 'ck_destination_purged')
"""


def constraints(schema: str) -> list[str] | None:
    with connection.cursor() as cursor:
        cursor.execute(CONSTRAINTS, {"schema": schema})
        row = cursor.fetchone()
    assert row is not None
    found: list[str] | None = row[0]
    return found


def test_it_applies_undoes_and_applies_again(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    both = ["ck_destination_credentials", "ck_destination_purged"]
    assert all(constraints(schema) == both for schema in every)

    for schema in every:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
        assert constraints(schema) == ["ck_destination_credentials"]

    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(constraints(schema) == both for schema in every)


def test_it_refuses_to_undo_while_an_emptied_destination_exists(acme):
    with acme:
        destination = create_destination(deleted=True, routed=False)
        Destination.objects.filter(pk=destination.pk).update(
            credentials_ciphertext=None,
            key_id="",
            config={},
            purged_at=database_clock() - timedelta(minutes=1),
        )

    with pytest.raises(IntegrityError):
        call_command(
            "migrate_schemas", *BEFORE, schema_name=acme.schema_name, verbosity=0
        )
