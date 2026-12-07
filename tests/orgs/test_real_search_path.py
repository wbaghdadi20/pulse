"""Postgres's own search_path, not django-tenants' record of it, after real rollbacks:
with TENANT_LIMIT_SET_CALLS the library sends SET search_path only when its record
says the schema changed, so a record that outlives a rollback would send queries to
the schema before. No test transaction here (the `committed` fixture)."""

from typing import Any, cast

import pytest
from django.db import connection, transaction

from monitors.models import Monitor
from orgs.tenancy import current_schema, in_schema
from tests.conftest import postgres_schema, schema_of


class Boom(Exception):
    pass


def test_a_rolled_back_transaction_leaves_the_connection_where_it_is_believed(
    committed,
):
    with in_schema(schema_of("globex")):
        with pytest.raises(Boom), transaction.atomic():
            Monitor.objects.count()
            raise Boom

        assert (current_schema(), postgres_schema()) == (schema_of("globex"),) * 2

    assert postgres_schema() == current_schema() == schema_of("acme")


def test_a_rolled_back_savepoint_leaves_the_connection_where_it_is_believed(committed):
    tenants = cast(Any, connection)
    with transaction.atomic():
        Monitor.objects.count()
        try:
            with pytest.raises(Boom), transaction.atomic():
                # Switched inside the savepoint: its SET search_path is rolled back.
                tenants.set_schema(schema_of("globex"))  # noqa: TID251
                Monitor.objects.count()
                raise Boom

            assert (current_schema(), postgres_schema()) == (schema_of("globex"),) * 2
        finally:
            tenants.set_schema(schema_of("acme"))  # noqa: TID251
