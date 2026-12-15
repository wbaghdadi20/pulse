"""Two daily roll-ups at once, on two connections: the second waits on the first's
rows, then adds nothing. The rows are committed for the other connection to see
them: the committed fixture empties the tables afterwards."""

import threading
from datetime import UTC, datetime

from django.db import connection, transaction

from monitors import daily
from monitors.models import CheckDay
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import alive_from
from tests.monitors.test_daily_rollup import NOW
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us


def test_two_runs_at_once_write_each_row_once(committed):
    """The second waits on the first's rows, then adds nothing."""
    alive_from(
        create_monitor(contact=None, interval_s=60),
        datetime(2026, 11, 3, tzinfo=UTC),
    )
    second: list[object] = []

    def run() -> None:
        try:
            with committed:
                second.append(daily.roll_up_days(NOW))
        except Exception as exc:
            second.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    with transaction.atomic():
        assert daily.roll_up_days(NOW) == 7
        thread.start()
        wait_until_someone_waits_for_us()
    thread.join(10)

    assert second == [0]
    assert CheckDay.objects.count() == 7
