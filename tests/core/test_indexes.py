"""Every index is written by each insert and most updates, so each must earn it."""

import pytest
from django.db import connection

pytestmark = pytest.mark.django_db

REPEATED = """
WITH indexes AS (
    SELECT index.indrelid, index.indexrelid, index.indisunique, index.indnkeyatts,
           class.relname, index.indkey::int2[] AS columns, index.indclass::oid[] AS classes
    FROM pg_index AS index
    JOIN pg_class AS class ON class.oid = index.indexrelid
    WHERE class.relnamespace = current_schema()::regnamespace
      AND index.indpred IS NULL AND index.indexprs IS NULL
)
SELECT short.relname, long.relname
FROM indexes AS short
JOIN indexes AS long USING (indrelid)
WHERE short.indexrelid <> long.indexrelid
  AND NOT short.indisunique
  AND short.indnkeyatts < long.indnkeyatts
  AND short.columns[0:short.indnkeyatts - 1] = long.columns[0:short.indnkeyatts - 1]
  AND short.classes[0:short.indnkeyatts - 1] = long.classes[0:short.indnkeyatts - 1]
ORDER BY 1, 2
"""


def test_no_index_repeats_the_start_of_another():
    """A foreign key gets one by itself: db_index=False where another index or unique
    constraint already starts with its column."""
    with connection.cursor() as cursor:
        cursor.execute(REPEATED)
        assert cursor.fetchall() == []
