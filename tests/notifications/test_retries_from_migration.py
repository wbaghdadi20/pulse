"""notifications 0010 on two organizations and the template: the column comes, goes and
comes back, and a destination written without it keeps everything else."""

import pytest
from django.core.management import call_command
from django.db import connection

from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import create_destination

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("notifications", "0009_no_url_fingerprint")


def schemas_with_the_column() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_schema FROM information_schema.columns"
            " WHERE table_name = 'destinations' AND column_name = 'retries_from'"
        )
        return {schema for (schema,) in cursor.fetchall()}


def test_the_column_goes_and_comes_back_everywhere(acme, globex):
    everywhere = {acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA}
    with acme:
        destination = create_destination()
    assert everywhere <= schemas_with_the_column()

    for schema in everywhere:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
    assert not everywhere & schemas_with_the_column()

    call_command("migrate_all", "--no-input", verbosity=0)
    assert everywhere <= schemas_with_the_column()
    with acme:
        before = destination.name, destination.config
        destination.refresh_from_db()
        assert (destination.name, destination.config) == before
        assert destination.retries_from is None
