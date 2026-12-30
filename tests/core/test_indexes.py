"""Every index is written by each insert and most updates, so each must earn it."""

import pytest
from django.db import connection

pytestmark = pytest.mark.django_db

REPEATED = """
WITH indexes AS (
    SELECT index.indrelid, index.indexrelid, index.indisunique, index.indnkeyatts,
           index.indnatts, class.relname, class.relam, index.indkey::int2[] AS columns, index.indclass::oid[] AS classes
    FROM pg_index AS index
    JOIN pg_class AS class ON class.oid = index.indexrelid
    WHERE class.relnamespace = current_schema()::regnamespace
      AND index.indpred IS NULL AND index.indexprs IS NULL
)
SELECT short.relname, long.relname
FROM indexes AS short
JOIN indexes AS long USING (indrelid, relam)
WHERE short.indexrelid <> long.indexrelid
  AND NOT short.indisunique
  AND short.indnatts = short.indnkeyatts -- one that INCLUDEs columns is no repeat
  AND (short.indnkeyatts < long.indnkeyatts
       -- the same columns: the plain one beside a unique one, else the newer one
       OR short.indnkeyatts = long.indnkeyatts
          AND (long.indisunique OR short.indexrelid > long.indexrelid))
  AND short.columns[0:short.indnkeyatts - 1] = long.columns[0:short.indnkeyatts - 1]
  AND short.classes[0:short.indnkeyatts - 1] = long.classes[0:short.indnkeyatts - 1]
ORDER BY 1, 2
"""


def repeated() -> list[tuple[str, str]]:
    with connection.cursor() as cursor:
        cursor.execute(REPEATED)
        return list(cursor.fetchall())


def test_no_index_repeats_another_or_its_start():
    """A foreign key gets one by itself: db_index=False where another index or unique
    constraint already starts with its column."""
    assert repeated() == []


@pytest.mark.parametrize(
    ("columns", "other"),
    [
        ("deliveries (destination_id)", "ix_delivery_destination_order"),
        ("deliveries (created_at)", "ix_delivery_created"),
        ("deliveries (public_id)", "uq_delivery_public_id"),
    ],
    ids=["the start of one", "the same as one", "the same as a unique one"],
)
def test_an_index_that_repeats_one_is_found(columns, other):
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE INDEX again ON {columns}")

    assert ("again", other) in repeated()
