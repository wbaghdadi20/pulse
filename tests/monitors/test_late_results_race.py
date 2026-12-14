"""Two results saving last_checked_at at once, on two connections: the newer stays,
whichever commits last. The rows are committed for the other connection to see
them, so there is no test transaction: the fixture cleans up."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from monitors import services
from monitors.models import Monitor
from orgs import tenancy
from tests.conftest import create_monitor
from tests.teams.test_team_delete_race import while_the_first_holds

T0 = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
NEWER = T0 + timedelta(seconds=5)


@pytest.fixture
def shop(committed) -> Iterator[Monitor]:
    monitor = create_monitor(contact=None, name="race-shop")
    try:
        yield monitor
    finally:
        Monitor.objects.filter(pk=monitor.pk).delete()


@pytest.mark.parametrize(
    ("first", "second"), [(NEWER, T0), (T0, NEWER)], ids=["newer first", "older first"]
)
def test_the_newer_result_stays_whichever_commits_last(shop, first, second):
    schema = tenancy.current_schema()

    def other_connection() -> None:
        with tenancy.in_schema(schema):
            services._checked(shop.pk, second)

    while_the_first_holds(lambda: services._checked(shop.pk, first), other_connection)

    shop.refresh_from_db()
    assert shop.last_checked_at == NEWER
