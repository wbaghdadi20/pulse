"""Folding beside the other writers of a monitor's periods, on two connections. The
rows are committed for the other connection to see them: the fixtures clean up."""

from datetime import timedelta

import pytest
from django.db import connection, transaction

from core.db import database_clock
from monitors import daily, folding, intervals, retention
from monitors.models import Monitor, MonitorIntervalPeriod
from orgs.tenancy import logged_as
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import alive_from
from tests.monitors.test_folding import (
    NOW,
    changed_at,
    figures,
    folded_hours,
)
from tests.monitors.test_timeline import TENTH, at, every
from tests.teams.test_team_delete_race import while_the_first_holds


@pytest.fixture
def busy(committed) -> Monitor:
    """Hours of three days ago, committed: one with two changes in it."""
    monitor = alive_from(create_monitor(None, interval_s=60), at("2026-11-09"))
    changed_at(monitor, ("11:10", 30), ("11:20", 60))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:20")
    retention.roll_up(NOW)
    return monitor


def test_two_folds_at_once_count_each_period_once(committed, busy):
    before = figures()

    def second() -> int:
        with committed:
            return folding.fold()

    assert while_the_first_holds(folding.fold, second) == 0

    assert folded_hours(busy) == {"11:00": (600, 20, 30)}
    assert figures() == before


@pytest.mark.parametrize(
    "write",
    [
        lambda pk: Monitor.all_objects.filter(pk=pk).update(interval_s=300),
        lambda pk: Monitor.all_objects.filter(pk=pk).update(
            deleted_at=database_clock(),
            purge_after=database_clock() + timedelta(days=7),
        ),
        lambda pk: Monitor.all_objects.filter(pk=pk).delete(),
    ],
    ids=["an interval change", "a deletion", "a purge"],
)
def test_no_write_of_a_monitor_waits_for_a_fold(committed, busy, write):
    before = figures()

    def second() -> None:
        with committed:
            write(busy.pk)

    while_the_first_holds(folding.fold, second, second_waits=False)

    assert folded_hours(busy) == {"11:00": (600, 20, 30)}
    if Monitor.objects.filter(pk=busy.pk).exists():
        assert figures() == before
    (last,) = MonitorIntervalPeriod.objects.filter(monitor_id=busy.pk).order_by(
        "-since"
    )[:1]
    first = MonitorIntervalPeriod.objects.filter(monitor_id=busy.pk).earliest("since")
    assert last.counts_from == first.counts_from


def test_a_lock_held_too_long_leaves_the_rest_to_the_next_run(committed, busy, caplog):
    def hold() -> None:
        with connection.cursor() as cursor:
            cursor.execute("LOCK TABLE folded_hours")

    def second() -> int:
        with committed, logged_as(committed):
            return folding.fold()

    assert while_the_first_holds(hold, second, second_waits=False) == 0

    assert "acme" in caplog.text and "the next run goes on" in caplog.text
    assert folding.fold() == 1
    assert folded_hours(busy) == {"11:00": (600, 20, 30)}


def test_an_organizations_restore_beside_a_fold_changes_neither(committed, busy):
    """Deleted at 11:40 and restored at 13:30, its hours already summed up."""
    stopped, resumed = at(TENTH + "11:40"), at(TENTH + "13:30")

    def second() -> None:
        with committed, transaction.atomic():
            intervals.resume(stopped, resumed)

    while_the_first_holds(folding.fold, second, second_waits=False)

    assert folded_hours(busy) == {"11:00": (600, 20, 30)}
    periods = MonitorIntervalPeriod.objects.filter(monitor_id=busy.pk)
    assert list(periods.order_by("since").values_list("since", "until")) == [
        (at("2026-11-09"), at(TENTH + "11:10")),
        (at(TENTH + "11:20"), stopped),
        (resumed, None),
    ]
    after = figures()
    assert folding.fold() == 1, "the period the restore ended"
    assert figures() == after


def test_history_deleted_beside_a_fold_leaves_the_monitors_newest_period(
    committed, busy
):
    """Both delete the two short periods of 11:10 and 11:20: the second waits."""
    MonitorIntervalPeriod.objects.filter(monitor_id=busy.pk, until=None).update(
        until=at(TENTH + "11:50")
    )
    changed = at(TENTH + "11:50")
    MonitorIntervalPeriod.objects.create(
        monitor_id=busy.pk, interval_s=300, since=changed, counts_from=changed
    )
    years_later = NOW + timedelta(days=1000)

    def second() -> int:
        with committed:
            return daily.forget_days(years_later)

    while_the_first_holds(folding.fold, second)

    left = MonitorIntervalPeriod.objects.filter(monitor_id=busy.pk).order_by("since")
    assert list(left.values_list("since", "until")) == [
        (at("2026-11-09"), at(TENTH + "11:10")),
        (changed, None),
    ]
    assert folded_hours(busy) == {}
