"""Interval periods folded into the hour they began and ended in (docs/adr/0065, part
2): what stays, and that no figure moves. Random histories: test_time_read.py, and
after a rollback test_timeline.py."""

from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models import Q

from core.db import database_clock
from monitors import daily, estimates, folding, intervals, retention, tasks, uptime
from monitors.models import CheckHour, FoldedHour, Monitor, MonitorIntervalPeriod
from orgs.tenancy import logged_as
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import (
    alive_from,
    deleted_at,
    interval_changed_at,
    restored_at,
)
from tests.monitors.test_hour_estimates import back_on_v0_2_0, old_hour
from tests.monitors.test_timeline import (
    HOUR,
    MANY_CHANGES,
    TENTH,
    alive,
    at,
    every,
    hours,
    one,
    rows_read,
)

pytestmark = pytest.mark.django_db

NOW = at(TENTH + "14:20")


def begins(monitor: Monitor) -> list[str]:
    periods = MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk)
    found = periods.order_by("since", "pk").values_list("since", flat=True)
    return [f"{since:%H:%M}" for since in found]


def folded_hours(monitor: Monitor) -> dict[str, tuple[int, int, int]]:
    """Seconds monitored, checks due and the shortest interval of each."""
    rows = FoldedHour.objects.filter(monitor_id=monitor.pk).order_by("hour")
    return {
        f"{row.hour:%H:%M}": (
            row.monitored_ms // 1000,
            row.checks_due,
            row.shortest_interval_s,
        )
        for row in rows
    }


def figures(now: datetime = NOW) -> list[Any]:
    """What every reader gets its time from: by day, and by hour and team."""
    return [
        uptime.time_per_day(Q(), 7, now),
        [day.time for day in daily.figures(date(2026, 11, 9), now.date(), now)],
    ]


def changed_at(monitor: Monitor, *moments: tuple[str, int]) -> None:
    for moment, seconds in moments:
        interval_changed_at(monitor, seconds, at(TENTH + moment))


def test_the_periods_inside_a_finished_hour_become_its_row():
    monitor = alive(60, at("2026-11-09"))
    changed_at(monitor, ("11:10", 30), ("11:20", 90), ("11:50", 60), ("12:30", 300))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:00")
    retention.roll_up(NOW)
    before = figures()

    assert folding.fold() == 2

    assert begins(monitor) == ["00:00", "11:50", "12:30"]
    # Ten minutes at 30 s, half an hour at 90 s.
    assert folded_hours(monitor) == {"11:00": (2400, 40, 30)}
    assert figures() == before
    assert folding.fold() == 0


def test_a_later_fold_adds_to_the_hours_row():
    """A period can wait for a newer check: the hour then has its row already."""
    monitor = alive(3600, at("2026-11-09"))
    changed_at(monitor, ("11:10", 60), ("11:20", 1800), ("11:40", 3600))
    one(monitor, TENTH + "11:25")
    retention.roll_up(at(TENTH + "13:20"))
    before = figures()

    assert folding.fold() == 1
    assert begins(monitor) == ["00:00", "11:20", "11:40"], "its newest check's stays"
    assert figures() == before

    one(monitor, TENTH + "13:10")
    retention.roll_up(NOW)
    before = figures()
    assert folding.fold() == 1

    assert folded_hours(monitor) == {"11:00": (1800, 11, 60)}
    assert figures() == before


def test_an_unfinished_hour_and_a_monitors_first_period_are_left_alone():
    monitor = alive(60, at(TENTH + "11:05"))
    changed_at(monitor, ("11:10", 30), ("14:05", 60), ("14:10", 30))
    every(monitor, 60, TENTH + "11:05", TENTH + "14:20")
    retention.roll_up(NOW)

    assert folding.fold() == 0

    assert begins(monitor) == ["11:05", "11:10", "14:05", "14:10"]


def test_a_restore_after_the_folded_hours_still_starts_a_new_run():
    """Nothing is due in the ten seconds after it, though the periods before are gone."""
    monitor = alive(60, at("2026-11-09"))
    changed_at(monitor, ("11:10", 30))
    deleted_at(monitor, at(TENTH + "11:20"))
    restored_at(monitor, at(TENTH + "11:30"))
    changed_at(monitor, ("11:40", 60), ("12:10", 30))
    every(monitor, 60, TENTH + "10:00", TENTH + "11:20")
    every(monitor, 60, TENTH + "11:30", TENTH + "14:20")
    retention.roll_up(NOW)
    before = figures()

    assert folding.fold() == 2

    assert folded_hours(monitor) == {"11:00": (600 + 590, 40, 30)}
    assert figures() == before


def test_the_cost_of_a_read_follows_the_hours_not_the_changes():
    monitor = alive(10, at("2026-11-09"))
    every(monitor, 10, TENTH + "00:00", TENTH + "14:20")
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM monitor_interval_periods")
        cursor.execute(MANY_CHANGES, [monitor.pk, at(TENTH + "00:30"), "2 seconds"])
    retention.roll_up(NOW)
    before = figures()

    folding.fold()

    done = MonitorIntervalPeriod.objects.filter(until__lt=at(TENTH + "11:00"))
    assert done.count() <= 12
    assert FoldedHour.objects.count() <= 14
    assert figures() == before
    # From 11:36 on nothing changed. Before the fold this read 20,000 periods.
    ctes, params = uptime.time_statement(
        Monitor.objects.all(), at(TENTH + "00:00"), at(TENTH + "14:00"), "hour"
    )
    with connection.cursor() as cursor:
        cursor.execute(
            f"EXPLAIN (ANALYZE, FORMAT JSON) WITH {ctes} SELECT * FROM time", params
        )
        (([plan],),) = cursor.fetchall()
    assert rows_read(plan["Plan"]) < 2_000


def test_a_monitor_deleted_in_a_folded_hour_gets_no_time_after_it():
    """Restored for twenty minutes, checked once a day: the check would cover the next
    hours. A rollback left another monitor's hours to estimate."""
    gone = alive(86_400, at("2026-11-08"))
    deleted_at(gone, at(TENTH + "08:50"))
    restored_at(gone, at(TENTH + "09:20"))
    one(gone, TENTH + "09:30")
    deleted_at(gone, at(TENTH + "09:40"))
    restored_at(gone, at(TENTH + "12:20"))
    one(gone, TENTH + "12:30")
    busy = alive_from(create_monitor(name="busy", interval_s=60), at("2026-11-08"))
    retention.roll_up(at(TENTH + "13:30"))
    assert folding.fold() == 1
    CheckHour.objects.create(
        monitor=busy,
        hour=at(TENTH + "13:00"),
        checks=60,
        failures=0,
        latency_buckets={},
    )
    before = figures()

    assert estimates.fill() == 2, "13:00 of both"

    deleted_hours = [at(TENTH + "10:00"), at(TENTH + "11:00")]
    assert not CheckHour.objects.filter(monitor=gone, hour__in=deleted_hours).exists()
    assert figures() == before


def test_while_hours_wait_for_an_estimate_a_read_adds_hours_and_changes_up():
    """v0.2.0's hours, and a change every two minutes of them. Twice as many of both
    read twice as much, not four times."""
    monitor = alive(10, at("2026-10-31"))

    def rows_read_with(days: int) -> int:
        CheckHour.objects.all().delete()
        start, end = at("2026-10-31"), at("2026-10-31") + timedelta(days=days)
        CheckHour.objects.bulk_create(
            CheckHour(
                monitor=monitor,
                hour=start + n * HOUR,
                checks=360,
                failures=n % 7,
                latency_buckets={},
            )
            for n in range(days * 24)
        )
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM monitor_interval_periods")
            cursor.execute(MANY_CHANGES, [monitor.pk, start, "2 minutes"])
        MonitorIntervalPeriod.objects.filter(since__gte=end).delete()
        ctes, params = uptime.time_statement(Monitor.objects.all(), start, end, "day")
        with connection.cursor() as cursor:
            cursor.execute(
                f"EXPLAIN (ANALYZE, FORMAT JSON) WITH {ctes} SELECT * FROM time",
                params,
            )
            (([plan],),) = cursor.fetchall()
        return rows_read(plan["Plan"])

    assert rows_read_with(8) < 2.5 * rows_read_with(4)


def test_it_stops_when_its_time_is_spent_and_the_next_run_goes_on(
    acme, monkeypatch, caplog
):
    monitor = alive(60, at("2026-11-09"))
    changed_at(monitor, *((f"11:{minute}", minute) for minute in range(10, 22)))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:20")
    retention.roll_up(NOW)
    before = figures()
    monkeypatch.setattr(folding, "BATCH", 4)
    ticks = iter(range(0, 1000, 9))
    monkeypatch.setattr(folding, "clock", lambda: next(ticks))

    # At 0 s it starts, at 9 s and 18 s a batch, at 27 s it stops.
    with logged_as(acme):
        assert folding.fold() == 7
    assert "acme" in caplog.text and "the next run goes on" in caplog.text
    assert figures() == before

    with logged_as(acme):
        assert folding.fold() == 4
    assert folded_hours(monitor) == {"11:00": (660, 50, 10)}
    assert figures() == before


def test_periods_that_never_fold_keep_no_run_from_the_newest_changes(acme, monkeypatch):
    """Twelve monitors created and deleted within an hour, whose first periods stay:
    more than the two batches a run has time for. Each hour's changes are folded all the
    same, by the first run after it."""
    for n in range(12):
        gone = alive_from(create_monitor(name=f"gone {n}"), at(TENTH + "10:05"))
        deleted_at(gone, at(TENTH + "10:10"))
    monitor = alive(60, at("2026-11-09"))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:20")
    monkeypatch.setattr(folding, "BATCH", 4)

    for hour in ("11", "12", "13"):
        changed_at(monitor, (f"{hour}:10", 30), (f"{hour}:20", 300), (f"{hour}:30", 60))
        retention.roll_up(at(f"{TENTH}{hour}:10") + HOUR)
        ticks = iter(range(0, 1000, 9))
        monkeypatch.setattr(folding, "clock", lambda ticks=ticks: next(ticks))
        with logged_as(acme):
            assert folding.fold() == 2

        assert f"{hour}:00" in folded_hours(monitor)

    left = MonitorIntervalPeriod.objects.exclude(monitor_id=monitor.pk)
    assert left.count() == 12


def test_a_job_that_dies_while_folding_keeps_its_hours_and_the_next_run_goes_on(
    monkeypatch,
):
    monitor = alive(60, at("2026-11-09"))
    changed_at(monitor, *((f"11:{minute}", minute) for minute in range(10, 22)))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:20")
    monkeypatch.setattr(folding, "BATCH", 4)
    ticks = iter([0, 1, 2])
    monkeypatch.setattr(folding, "clock", lambda: next(ticks))

    with pytest.raises(StopIteration):
        tasks._roll_up()

    assert CheckHour.objects.filter(hour=at(TENTH + "11:00")).exists()
    assert begins(monitor)[-1] == "11:21"
    assert len(begins(monitor)) == 13 - 7, "two batches are done"
    before = figures()
    monkeypatch.undo()
    tasks._roll_up()
    assert folded_hours(monitor) == {"11:00": (660, 50, 10)}
    assert figures() == before


def test_nothing_is_folded_from_the_first_hour_without_its_time_on():
    """Hours v0.2.0 summed up after a rollback, whose estimate needs their periods."""
    monitor = alive(60, at("2026-11-09"))
    for hour in (10, 11, 12):
        changed_at(monitor, (f"{hour}:10", 30), (f"{hour}:20", 60))
    every(monitor, 60, TENTH + "10:00", TENTH + "14:20")
    retention.roll_up(at(TENTH + "11:10"))
    back_on_v0_2_0(TENTH + "11:00", TENTH + "13:00")

    assert estimates.first_missing() == at(TENTH + "11:00")
    assert folding.fold() == 1
    assert list(folded_hours(monitor)) == ["10:00"]

    retention.roll_up(NOW)
    before = figures()
    assert folding.fold() == 2
    assert list(folded_hours(monitor)) == ["10:00", "11:00", "12:00"]
    assert figures() == before


def test_an_estimate_knows_the_shortest_interval_of_a_folded_hour():
    """A check of 11:00, at two hours, covers 12:00 too, unless the interval was a
    minute for a while: which of the two it ran at is not known then."""
    monitor = alive(7200, at("2026-11-09"))
    changed_at(monitor, ("11:10", 60), ("11:20", 7200))
    one(monitor, TENTH + "11:05")
    one(monitor, TENTH + "15:00")
    retention.roll_up(at(TENTH + "12:10"))
    assert folding.fold() == 1
    old_hour(create_monitor(name="another"), TENTH + "13:00")

    estimates.fill()

    assert "10T12" not in hours(monitor)


def test_an_organizations_restore_closes_periods_of_hours_not_folded_yet():
    """Deleted at 11:40 and restored at 14:10: no hourly job ran in between."""
    monitor = alive(60, at("2026-11-09"))
    changed_at(monitor, ("11:10", 30), ("11:20", 60))
    every(monitor, 60, TENTH + "10:00", TENTH + "11:40")
    retention.roll_up(at(TENTH + "11:10"))
    folding.fold()

    intervals.resume(at(TENTH + "11:40"), at(TENTH + "14:10"))
    every(monitor, 60, TENTH + "14:10", TENTH + "14:20")
    before = figures()
    retention.roll_up(NOW)
    assert figures() == before
    folding.fold()

    assert figures() == before
    in_all = uptime.in_all(uptime.time_per_day(Q(), 1, NOW)[monitor.pk])
    # From 14:00 the day before to 11:40, and ten minutes less one grace.
    assert in_all.eligible_ms == (21 * 3600 + 40 * 60 + 590) * 1000


def test_what_no_day_kept_needs_is_deleted_and_the_first_period_stays(settings):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    now = at("2026-11-10")
    oldest = now - timedelta(days=100)
    monitor = alive_from(create_monitor(interval_s=60), oldest - timedelta(days=30))
    interval_changed_at(monitor, 30, oldest - timedelta(days=20))
    interval_changed_at(monitor, 300, oldest - timedelta(days=10))
    for hour in (oldest - HOUR, oldest):
        FoldedHour.objects.create(
            monitor_id=monitor.pk,
            hour=hour,
            monitored_ms=1,
            checks_due=1,
            shortest_interval_s=60,
        )
    before = uptime.time_per_day(Q(), 90, now)

    daily.forget_days(now)

    kept = MonitorIntervalPeriod.objects.order_by("since")
    assert list(kept.values_list("interval_s", flat=True)) == [60, 300]
    assert list(FoldedHour.objects.values_list("hour", flat=True)) == [oldest]
    assert uptime.time_per_day(Q(), 90, now) == before


@pytest.mark.starts_in_public
def test_the_hourly_job_folds_each_organizations_own_periods(acme, globex):
    hour = retention.start_of_hour(database_clock()) - 3 * HOUR
    monitors = {}
    for org in (acme, globex):
        with org:
            monitor = alive_from(create_monitor(None, interval_s=60), hour - HOUR)
            if org == acme:
                interval_changed_at(monitor, 30, hour + timedelta(minutes=10))
                interval_changed_at(monitor, 60, hour + timedelta(minutes=20))
            for minutes in range(0, 180, 10):
                monitor.checks.create(
                    checked_at=hour + timedelta(minutes=minutes),
                    outcome="up",
                    latency_ms=10,
                )
            monitors[org.slug] = monitor

    tasks.roll_up_checks()

    with acme:
        assert list(FoldedHour.objects.values_list("monitor_id", "hour")) == [
            (monitors["acme"].pk, hour)
        ]
    with globex:
        assert not FoldedHour.objects.exists()
