"""pg_dump locks every table and sequence until it ends (docs/adr/0029, amended
2026-12-26): a new one in the tenant schema lowers how many organizations it bears."""

from pathlib import Path

import pytest
from django.db import connection

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("document", ["README.md", "ARCHITECTURE.md"])
def test_the_documents_give_todays_locks_per_organization(acme, document):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_class "
            "WHERE relnamespace = %s::regnamespace AND relkind IN ('r', 'S')",
            [acme.schema_name],
        )
        locks = cursor.fetchone()[0]

    assert f"{locks} per organization" in (ROOT / document).read_text()
