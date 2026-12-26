"""The daily roll-up, run by the hourly job: complete days into check_days, once,
oldest first, 31 at most per run, and never again; days and closed team periods
older than PULSE_DAILY_ROLLUP_DAYS deleted."""

import logging
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone

from monitors import daily, retention, rollup, tasks
from monitors.models import (
    Check,
    CheckDay,
    CheckHour,
    FoldedHour,
    Monitor,
    MonitorIntervalPeriod,
    MonitorTeamPeriod,
)
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import (
    alive_from,
    checks_every_minute,
    deleted_at,
    restored_at,
)

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 3)
# 00:30 on the 10th: the last hour of the 9th has been over for more than five
# minutes, so the 9th is complete.
NOW = datetime(2026, 11, 10, 0, 30, tzinfo=UTC)
LAST_COMPLETE = date(2026, 11, 9)


def stored() -> list[dict[str, Any]]:
    return [
        {k: v for k, v in row.items() if k != "id"}
        for row in CheckDay.objects.order_by("monitor_id", "day", "team_id").values()
    ]


def days_stored() -> list[date]:
    return sorted(set(CheckDay.objects.values_list("day", flat=True)))


@pytest.fixture
def monitor() -> Monitor:
    """Alive since the 3rd, a check a minute on the 3rd and the 9th."""
    monitor = alive_from(
        create_monitor(interval_s=60), datetime(2026, 11, 3, tzinfo=UTC)
    )
    checks_every_minute(monitor, range(24))
    checks_every_minute(monitor, range(24), day=6)
    return monitor


def test_every_complete_day_is_stored_as_the_figures_say(monitor):
    expected = [asdict(f) for f in daily.figures(DAY, LAST_COMPLETE, NOW)]

    assert daily.roll_up_days(NOW) == 7

    assert stored() == expected
    assert days_stored() == [DAY + timedelta(days=n) for n in range(7)]


def test_the_day_still_running_waits(monitor):
    daily.roll_up_days(NOW)

    assert max(days_stored()) == LAST_COMPLETE


def test_a_day_waits_until_its_last_hour_has_settled(monitor):
    """Five minutes past midnight, as the hourly roll-up waits for an hour."""
    daily.roll_up_days(datetime(2026, 11, 10, 0, 4, tzinfo=UTC))

    assert max(days_stored()) == LAST_COMPLETE - timedelta(days=1)


def test_rolling_up_again_adds_nothing(monitor):
    daily.roll_up_days(NOW)
    before = stored()

    assert daily.roll_up_days(NOW) == 0
    assert daily.roll_up_days(NOW + timedelta(hours=5)) == 0

    assert stored() == before


def test_a_run_from_the_same_place_twice_writes_each_row_once(monitor, monkeypatch):
    """Two runs that both read the same watermark: the second adds nothing."""
    daily.roll_up_days(NOW)
    before = stored()
    monkeypatch.setattr(daily, "rolled_until", lambda: None)

    assert daily.roll_up_days(NOW) == 0

    assert stored() == before


def test_the_next_run_carries_on_from_the_newest_day(monitor):
    daily.roll_up_days(NOW)

    assert daily.roll_up_days(NOW + timedelta(days=1)) == 1

    assert max(days_stored()) == LAST_COMPLETE + timedelta(days=1)


def test_a_stored_day_never_changes_once_its_checks_and_hours_are_gone(monitor):
    """As after the purge (ticket 48) or when the hourly rows expire."""
    retention.roll_up(NOW)
    daily.roll_up_days(NOW)
    before = stored()

    Check.objects.all().delete()
    CheckHour.objects.all().delete()
    daily.roll_up_days(NOW + timedelta(days=2))

    assert stored()[: len(before)] == before


def test_the_first_run_starts_at_the_horizon_and_rolls_31_days_at_most(settings):
    settings.PULSE_DAILY_ROLLUP_DAYS = 400
    now = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)
    alive_from(create_monitor(interval_s=60), datetime(2020, 1, 1, tzinfo=UTC))
    horizon = date(2025, 11, 10)

    assert daily.roll_up_days(now) == 31
    assert days_stored() == [horizon + timedelta(days=n) for n in range(31)]

    daily.roll_up_days(now)

    assert days_stored()[-1] == horizon + timedelta(days=61)


def test_days_whose_hours_were_gone_before_the_first_run_are_rows_of_no_data(
    settings,
):
    """Never up: a report reads them as without checks."""
    now = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)
    alive_from(create_monitor(interval_s=60), datetime(2020, 1, 1, tzinfo=UTC))

    daily.roll_up_days(now)

    assert {(r["checks"], r["eligible_ms"], r["judged_ms"]) for r in stored()} == {
        (0, 24 * 3_600_000, 0)
    }


def test_days_before_the_first_monitor_are_skipped_not_waited_on():
    """No row for a day nobody monitored, so the next run must not start there."""
    alive_from(create_monitor(interval_s=60), datetime(2026, 11, 8, 12, tzinfo=UTC))

    daily.roll_up_days(NOW)

    assert days_stored() == [date(2026, 11, 8), LAST_COMPLETE]


def test_a_gap_with_no_monitor_alive_is_skipped(settings):
    gone = alive_from(
        create_monitor(name="gone", interval_s=60), datetime(2026, 6, 1, tzinfo=UTC)
    )
    Monitor.all_objects.filter(pk=gone.pk).update(
        deleted_at=datetime(2026, 6, 2, 12, tzinfo=UTC),
        purge_after=datetime(2026, 6, 9, tzinfo=UTC),
    )
    alive_from(
        create_monitor(name="new", interval_s=60), datetime(2026, 11, 8, tzinfo=UTC)
    )

    daily.roll_up_days(NOW)
    daily.roll_up_days(NOW)

    assert days_stored() == [
        date(2026, 6, 1),
        date(2026, 6, 2),
        date(2026, 11, 8),
        LAST_COMPLETE,
    ]


@pytest.mark.parametrize("away", [1, 31, 32, 90])
def test_days_are_stored_again_after_the_only_monitor_was_deleted_and_restored(away):
    """However long nobody was monitored: a run stores 31 days at most, and must not
    begin with days that hold nothing, or each run after it does too."""
    back = datetime(2026, 11, 8, 12, tzinfo=UTC)
    monitor = alive_from(create_monitor(interval_s=60), back - timedelta(days=away + 2))
    deleted_at(monitor, back - timedelta(days=away))
    daily.roll_up_days(back - timedelta(days=away - 1))
    before = days_stored()
    restored_at(monitor, back)

    daily.roll_up_days(NOW)

    assert days_stored() == sorted({*before, date(2026, 11, 8), LAST_COMPLETE})


def test_a_monitor_restored_for_minutes_in_a_folded_hour_was_alive_that_day():
    monitor = alive_from(
        create_monitor(interval_s=60), datetime(2026, 9, 1, tzinfo=UTC)
    )
    deleted_at(monitor, datetime(2026, 9, 2, 12, tzinfo=UTC))
    restored_at(monitor, datetime(2026, 11, 6, 9, 10, tzinfo=UTC))
    deleted_at(monitor, datetime(2026, 11, 6, 9, 20, tzinfo=UTC))
    restored_at(monitor, datetime(2026, 11, 8, 12, tzinfo=UTC))
    daily.roll_up_days(datetime(2026, 9, 3, 1, tzinfo=UTC))
    MonitorIntervalPeriod.objects.filter(since__month=11, until__isnull=False).delete()
    FoldedHour.objects.create(
        monitor_id=monitor.pk,
        hour=datetime(2026, 11, 6, 9, tzinfo=UTC),
        monitored_ms=590_000,
        checks_due=10,
        shortest_interval_s=60,
    )

    daily.roll_up_days(NOW)

    assert days_stored()[2:] == [date(2026, 11, 6), date(2026, 11, 8), LAST_COMPLETE]


def test_with_no_monitor_there_is_nothing_to_do():
    assert daily.roll_up_days(NOW) == 0


def test_days_older_than_the_horizon_are_deleted_and_the_horizon_day_kept(settings):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    horizon = NOW.date() - timedelta(days=100)
    for day in (horizon - timedelta(days=1), horizon):
        CheckDay.objects.create(
            monitor_id=1,
            day=day,
            checks=0,
            failures=0,
            degraded=0,
            maintenance_checks=0,
            maintenance_failures=0,
            maintenance_degraded=0,
            eligible_ms=86_400_000,
            maintenance_ms=0,
            judged_ms=0,
            degraded_ms=0,
            down_ms=0,
            checks_due=1440,
        )

    assert daily.forget_days(NOW) == 1

    assert days_stored() == [horizon]


def test_closed_team_periods_older_than_the_horizon_are_deleted_open_ones_kept(
    settings,
):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    start = datetime.combine(NOW.date() - timedelta(days=100), datetime.min.time(), UTC)
    long_ago = start - timedelta(days=900)
    MonitorTeamPeriod.objects.bulk_create(
        [
            MonitorTeamPeriod(
                monitor_id=1, since=long_ago, until=start - timedelta(seconds=1)
            ),
            MonitorTeamPeriod(
                monitor_id=1, team_id=5, since=start - timedelta(seconds=1), until=start
            ),
            MonitorTeamPeriod(monitor_id=1, team_id=6, since=start),
            MonitorTeamPeriod(monitor_id=2, since=long_ago),
        ]
    )

    daily.forget_days(NOW)

    assert sorted(MonitorTeamPeriod.objects.values_list("monitor_id", "team_id")) == [
        (1, 5),
        (1, 6),
        (2, None),
    ]


def test_old_interval_periods_go_but_a_monitors_first_and_its_open_one(
    settings,
):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    start = datetime.combine(NOW.date() - timedelta(days=100), datetime.min.time(), UTC)
    long_ago = start - timedelta(days=900)
    just_before = start - timedelta(microseconds=1)
    MonitorIntervalPeriod.objects.bulk_create(
        [
            MonitorIntervalPeriod(
                monitor_id=1,
                interval_s=60,
                since=long_ago,
                until=long_ago + timedelta(days=1),
                counts_from=long_ago,
            ),
            MonitorIntervalPeriod(
                monitor_id=1,
                interval_s=120,
                since=long_ago + timedelta(days=1),
                until=just_before,
                counts_from=long_ago,
            ),
            MonitorIntervalPeriod(
                monitor_id=1,
                interval_s=300,
                since=just_before,
                until=start,
                counts_from=long_ago,
            ),
            MonitorIntervalPeriod(
                monitor_id=1, interval_s=600, since=start, counts_from=long_ago
            ),
            MonitorIntervalPeriod(
                monitor_id=2, interval_s=3600, since=long_ago, counts_from=long_ago
            ),
        ]
    )

    daily.forget_days(NOW)

    assert set(
        MonitorIntervalPeriod.objects.values_list("monitor_id", "interval_s")
    ) == {
        (1, 60),  # its first
        (1, 300),
        (1, 600),
        (2, 3600),
    }


# --- in the hourly job ----------------------------------------------------------------


def test_the_hourly_job_rolls_up_days_after_hours_and_counts_both():
    now = timezone.now()
    monitor = alive_from(create_monitor(interval_s=60), now - timedelta(days=3))
    # Never near the end of an hour: a check then stands for time in two.
    checked_at = retention.start_of_hour(now - timedelta(days=2)) + timedelta(
        minutes=30
    )
    Check.objects.create(
        monitor=monitor, checked_at=checked_at, outcome="up", latency_ms=9
    )

    counts = rollup.hourly()

    assert counts is not None
    hours, days, checks, old_hours, old_days = counts

    assert (hours, checks, old_hours, old_days) == (1, 0, 0, 0)
    assert days == CheckDay.objects.count() >= 2
    assert CheckDay.objects.filter(checks=1).count() == 1, "the hour was summed first"


@pytest.mark.starts_in_public
def test_the_task_logs_what_it_rolled_up_and_deleted(acme, caplog):
    caplog.set_level(logging.INFO, logger="monitors.tasks")
    with acme:
        alive_from(create_monitor(interval_s=60), timezone.now() - timedelta(days=3))

    tasks.roll_up_checks()

    with acme:
        days = CheckDay.objects.count()
    assert days >= 2
    assert (
        f"rolled up 0 monitor hours and {days} monitor days, deleted 0 checks,"
        " 0 old hours and 0 old days"
    ) in caplog.messages
