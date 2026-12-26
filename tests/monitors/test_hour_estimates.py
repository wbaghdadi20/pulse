"""The hours v0.2.0 summed up, before the upgrade or after a rollback, have counts and
no time. The hourly job measures those whose checks and intervals are still known, and
estimates the others, oldest first, 31 days a run (docs/adr/0065)."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone

from core.db import violated_constraint
from monitors import daily, estimates, retention, rollup, tasks
from monitors.models import Check, CheckDay, CheckHour, Monitor, MonitorIntervalPeriod
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import (
    alive_from,
    counted_again,
    deleted_at,
    interval_changed_at,
    restored_at,
)
from tests.monitors.test_timeline import TENTH, Time, at, hours, one, roll_up

pytestmark = pytest.mark.django_db

CREATED = at("2026-11-10T10:20")
UPGRADE = at("2026-11-20")


def monitor_at(interval_s: int, created: datetime = CREATED) -> Monitor:
    """Its history starts at the upgrade, as the migration leaves it."""
    name = f"monitor {Monitor.objects.count()}"
    monitor = alive_from(create_monitor(name=name, interval_s=interval_s), created)
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(since=UPGRADE)
    counted_again()
    return monitor


def old_hour(monitor: Monitor, hour: str, checks: int = 1, **counts: Any) -> None:
    """As v0.2.0 writes one: the columns it knows."""
    CheckHour.objects.create(
        monitor=monitor,
        hour=at(hour),
        checks=checks,
        failures=counts.pop("failures", 0),
        latency_buckets={"48": checks},
        **counts,
    )


def rolled_up_to(hour: str) -> None:
    """The roll-up's end, from another monitor's newest hour."""
    old_hour(monitor_at(60), hour)


def test_an_hour_counts_whole_and_is_shared_by_its_checks():
    monitor = monitor_at(60)
    old_hour(monitor, TENTH + "11:00", 60, failures=6, degraded=12)

    estimates.fill()

    assert hours(monitor) == {"10T11": Time(judged=3600, down=360, degraded=720)}


def test_checks_in_maintenance_share_the_hour_with_the_others():
    monitor = monitor_at(60)
    old_hour(
        monitor,
        TENTH + "11:00",
        60,
        failures=9,
        degraded=8,
        maintenance_checks=30,
        maintenance_failures=3,
        maintenance_degraded=5,
    )

    estimates.fill()

    assert hours(monitor) == {
        "10T11": Time(judged=1800, down=360, degraded=180, maintenance=1800)
    }


def test_shares_that_do_not_divide_never_pass_the_hour():
    monitor = monitor_at(60)
    old_hour(
        monitor,
        TENTH + "11:00",
        7,
        failures=3,
        degraded=3,
        maintenance_checks=1,
        maintenance_failures=1,
    )

    estimates.fill()

    row = CheckHour.objects.get(monitor=monitor)
    assert (row.judged_ms, row.down_ms, row.degraded_ms, row.maintenance_ms) == (
        3_600_000 - 514_285,
        2 * 3_600_000 // 7,
        3 * 3_600_000 // 7,
        514_285,
    )


def test_an_invalid_checks_share_is_unknown():
    """No release wrote these; an installation of main has them."""
    monitor = monitor_at(60)
    old_hour(monitor, TENTH + "11:00", 45, failures=15, invalid_checks=15)
    old_hour(monitor, TENTH + "12:00", 0, invalid_checks=60)

    estimates.fill()

    assert hours(monitor) == {"10T11": Time(judged=2700, down=900), "10T12": Time()}


def test_the_creation_hour_counts_from_one_grace_after_the_creation():
    """The same start as measured time: no day judges more than it could."""
    monitor = monitor_at(60)
    old_hour(monitor, TENTH + "10:00", 40)

    estimates.fill()

    assert hours(monitor) == {"10T10": Time(judged=2390)}


def test_the_hour_of_the_deletion_counts_up_to_it():
    monitor = monitor_at(60)
    MonitorIntervalPeriod.objects.update(since=CREATED)
    counted_again()
    deleted_at(monitor, at(TENTH + "12:30"))
    old_hour(monitor, TENTH + "12:00", 30)
    # v0.2.0 goes on checking a deleted monitor after a rollback.
    old_hour(monitor, TENTH + "13:00", 60)

    estimates.fill()

    assert hours(monitor) == {"10T12": Time(judged=1800), "10T13": Time()}


@pytest.mark.parametrize(
    ("interval_s", "covered"),
    [
        (60, ["10T11"]),
        (3600, ["10T11"]),
        (5400, ["10T11", "10T12"]),
        (7200, ["10T11", "10T12"]),
        (10_800, ["10T11", "10T12", "10T13"]),
    ],
)
def test_a_slow_check_covers_the_empty_hours_up_to_one_interval(interval_s, covered):
    monitor = monitor_at(interval_s)
    old_hour(monitor, TENTH + "11:00", failures=1)
    rolled_up_to(TENTH + "20:00")

    estimates.fill()

    assert hours(monitor) == dict.fromkeys(covered, Time(judged=3600, down=3600))


def test_the_next_check_ends_what_a_slow_one_covers():
    monitor = monitor_at(86_400)
    old_hour(monitor, TENTH + "11:00")
    old_hour(monitor, TENTH + "13:00", failures=1)
    rolled_up_to("2026-11-12")

    estimates.fill()

    found = hours(monitor)
    assert found["10T12"] == Time(judged=3600)
    assert found["10T13"] == found["11T12"] == Time(judged=3600, down=3600)
    assert max(found) == "11T12"


def test_a_slow_check_covers_nothing_past_the_deletion():
    monitor = monitor_at(86_400)
    MonitorIntervalPeriod.objects.update(since=CREATED)
    counted_again()
    deleted_at(monitor, at(TENTH + "12:30"))
    restored_at(monitor, at(TENTH + "15:00"))
    old_hour(monitor, TENTH + "11:00")
    rolled_up_to("2026-11-12")

    estimates.fill()

    assert hours(monitor) == {"10T11": Time(judged=3600), "10T12": Time(judged=1800)}


def test_no_estimate_passes_the_roll_ups_end():
    """A row of tomorrow would mark today's hours as summed up, and lose them."""
    monitor = monitor_at(86_400)
    old_hour(monitor, TENTH + "11:00")
    old_hour(monitor_at(60), TENTH + "13:00")
    end = retention.rolled_up_until()

    estimates.fill()

    assert retention.rolled_up_until() == end
    assert list(hours(monitor)) == ["10T11", "10T12", "10T13"]


def test_a_measured_hour_is_never_estimated_nor_covered():
    """The first hour this release sums up: 12:00, from the check at 11:40."""
    monitor = monitor_at(5400)
    old_hour(monitor, TENTH + "11:00")
    one(monitor, TENTH + "11:40", "down")
    roll_up(TENTH + "15:00")

    assert estimates.fill() == 1

    assert hours(monitor) == {
        "10T11": Time(judged=3600),
        "10T12": Time(judged=3600, down=3600),
        "10T13": Time(judged=610, down=610),
    }


def test_the_interval_is_the_one_in_force_at_the_hour():
    """v0.2.0 back for a while: the history went on recording."""
    monitor = alive_from(create_monitor(interval_s=7200), CREATED)
    interval_changed_at(monitor, 60, at(TENTH + "15:00"))
    old_hour(monitor, TENTH + "12:00")
    old_hour(monitor, TENTH + "16:00")
    rolled_up_to(TENTH + "20:00")

    estimates.fill()

    assert list(hours(monitor)) == ["10T12", "10T13", "10T16"]


def test_an_hour_before_the_creation_is_filled_with_no_time():
    monitor = monitor_at(60)
    old_hour(monitor, TENTH + "08:00")

    estimates.fill()

    assert hours(monitor) == {"10T08": Time()}
    assert estimates.first_missing() is None


def test_a_second_run_writes_nothing():
    old_hour(monitor_at(86_400), TENTH + "11:00")
    old_hour(monitor_at(60), TENTH + "14:00")

    assert estimates.fill() == 5
    before = list(CheckHour.objects.order_by("pk").values())
    assert estimates.fill() == 0

    assert list(CheckHour.objects.order_by("pk").values()) == before


def test_the_counts_of_an_estimated_hour_stay_as_they_were():
    monitor = monitor_at(60)
    old_hour(monitor, TENTH + "11:00", 60, failures=6, status_counts={"200": 54})
    time = (
        "judged_ms",
        "down_ms",
        "degraded_ms",
        "maintenance_ms",
        "time_estimated",
    )
    before = CheckHour.objects.values().get()

    estimates.fill()

    after = CheckHour.objects.values().get()
    assert {k: v for k, v in after.items() if k not in time} == {
        k: v for k, v in before.items() if k not in time
    }


def test_a_run_estimates_31_days_oldest_first():
    monitor = monitor_at(60, at("2026-08-01"))
    first = at("2026-08-10")
    for day in range(91):
        old_hour(monitor, (first + timedelta(days=day)).isoformat()[:19])

    assert [estimates.fill() for _ in range(4)] == [31, 31, 29, 0]


def test_a_slow_check_covers_hours_across_two_runs():
    monitor = monitor_at(86_400, at("2026-08-01"))
    for day in range(40):
        old_hour(monitor, (at("2026-08-10T11:00") + timedelta(days=day)).isoformat())

    assert [estimates.fill(), estimates.fill()] == [31 * 24, 8 * 24 + 1]

    assert set(hours(monitor).values()) == {Time(judged=3600)}


# --- in the hourly job --------------------------------------------------------------


def v0_2_0_sums_up(monitor: Monitor, start: datetime, hours_: int) -> None:
    """`hours_` whole hours of a check a minute, as v0.2.0's hourly rows."""
    CheckHour.objects.bulk_create(
        CheckHour(
            monitor=monitor,
            hour=start + timedelta(hours=n),
            checks=60,
            failures=0,
            latency_buckets={"48": 60},
        )
        for n in range(hours_)
    )


@pytest.fixture
def upgraded(monkeypatch) -> Monitor:
    """70 days of v0.2.0's hours, then the upgrade at 00:20 on 20 November."""
    now = UPGRADE + timedelta(minutes=20)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    monitor = monitor_at(60, UPGRADE - timedelta(days=70))
    v0_2_0_sums_up(monitor, UPGRADE - timedelta(days=70), 70 * 24)
    return monitor


def days_stored() -> list[date]:
    return sorted(CheckDay.objects.values_list("day", flat=True))


def test_a_day_waits_with_those_after_it_while_an_hour_of_it_has_no_estimate(upgraded):
    """The two keep the same pace on their own; whatever happens to one of them, a
    stored day never changes."""
    CheckHour.objects.filter(hour__lt=at("2026-09-13T15:00")).update(
        judged_ms=0, down_ms=0, degraded_ms=0, maintenance_ms=0
    )

    daily.roll_up_days()

    assert days_stored() == [date(2026, 9, 11), date(2026, 9, 12)]


def test_after_an_upgrade_the_days_are_stored_as_their_hours_are_estimated(upgraded):
    first = date(2026, 9, 11)
    newest = []
    for _ in range(4):
        assert rollup.hourly() is not None
        newest.append(max(days_stored(), default=None))

    assert newest == [
        first + timedelta(days=30),
        first + timedelta(days=61),
        date(2026, 11, 19),
        date(2026, 11, 19),
    ]
    assert days_stored() == [first + timedelta(days=n) for n in range(70)]


def test_a_run_that_dies_half_way_leaves_nothing_and_the_next_one_does_it_all(
    upgraded, monkeypatch
):
    one(upgraded, "2026-11-19T23:59")
    CheckHour.objects.filter(hour=at("2026-11-19T23:00")).delete()
    before = list(CheckHour.objects.order_by("pk").values())
    store_days = daily.roll_up_days

    def dies(*_: Any) -> int:
        store_days()
        raise OperationalError("the connection was lost")

    with monkeypatch.context() as patch:
        patch.setattr(daily, "roll_up_days", dies)
        with pytest.raises(OperationalError):
            rollup.hourly()

    assert list(CheckHour.objects.order_by("pk").values()) == before
    assert not CheckDay.objects.exists()

    for _ in range(3):
        rollup.hourly()

    assert estimates.first_missing() is None
    assert len(days_stored()) == 70
    assert Check.objects.count() == 1


@pytest.mark.starts_in_public
def test_the_task_estimates_each_organizations_own_hours(acme, globex):
    # A recent hour: the task runs on today's clock and deletes those over 91 days old.
    hour = retention.start_of_hour(timezone.now()) - timedelta(days=5)
    for org, failures in ((acme, 6), (globex, 30)):
        with org:
            created = hour - timedelta(minutes=40)
            monitor = alive_from(create_monitor(None, interval_s=60), created)
            old_hour(monitor, f"{hour:%Y-%m-%dT%H:%M}", 60, failures=failures)

    tasks.roll_up_checks()

    for org, down in ((acme, 360), (globex, 1800)):
        with org:
            assert hours(Monitor.objects.get()) == {
                f"{hour:%dT%H}": Time(judged=3600, down=down)
            }


def back_on_v0_2_0(start: str, end: str) -> None:
    """It sums up these hours, from their raw checks: no time, and no row for an hour
    without a check."""
    retention.roll_up(at(end) + retention.SETTLE)
    own = CheckHour.objects.filter(hour__gte=at(start), hour__lt=at(end))
    own.filter(checks=0, invalid_checks=0).delete()
    own.update(judged_ms=None, down_ms=None, degraded_ms=None, maintenance_ms=None)


def half_the_checks(monitor: Monitor, hours_: range) -> None:
    for hour in hours_:
        for minute in range(0, 60, 2):
            one(monitor, f"{TENTH}{hour}:{minute:02d}")


def estimated() -> list[str]:
    rows = CheckHour.objects.filter(time_estimated=True).order_by("hour")
    return [f"{hour:%dT%H}" for hour in rows.values_list("hour", flat=True)]


def test_after_a_rollback_v0_2_0s_hours_are_measured_from_their_raw_checks():
    monitor = alive_from(create_monitor(interval_s=60), at("2026-11-01"))
    half_the_checks(monitor, range(10, 15))
    roll_up(TENTH + "12:00")
    back_on_v0_2_0(TENTH + "12:00", TENTH + "14:00")

    roll_up(TENTH + "15:00")

    assert estimates.fill() == 0
    assert hours(monitor) == {
        f"10T{hour}": Time(judged=30 * 70) for hour in range(10, 15)
    }
    assert estimated() == []


def test_an_hour_v0_2_0_summed_up_whose_checks_are_gone_is_estimated_and_says_so():
    """A rollback longer than the raw checks are kept."""
    monitor = alive_from(create_monitor(interval_s=60), at("2026-11-01"))
    half_the_checks(monitor, range(10, 15))
    roll_up(TENTH + "11:00")
    back_on_v0_2_0(TENTH + "11:00", TENTH + "14:00")
    Check.objects.filter(checked_at__lt=at(TENTH + "13:00")).delete()

    roll_up(TENTH + "15:00")

    assert estimates.fill() == 2
    lost_checks, whole = Time(judged=30 * 70), Time(judged=3600)
    assert hours(monitor) == {
        "10T10": lost_checks,
        "10T11": whole,
        "10T12": whole,
        "10T13": lost_checks,
        "10T14": lost_checks,
    }
    assert estimated() == ["10T11", "10T12"]


def test_hours_before_the_history_are_estimated_though_their_checks_are_kept():
    """The interval may have changed since, and nothing says so."""
    monitor = monitor_at(60)
    MonitorIntervalPeriod.objects.update(since=at(TENTH + "12:20"))
    counted_again()
    never = create_monitor(name="deleted before the upgrade")
    MonitorIntervalPeriod.objects.filter(monitor_id=never.pk).update(
        since=at(TENTH + "09:00"), until=at(TENTH + "09:00")
    )
    half_the_checks(monitor, range(11, 15))
    back_on_v0_2_0(TENTH + "11:00", TENTH + "14:00")

    roll_up(TENTH + "15:00")

    assert estimates.fill() == 1
    assert estimated() == ["10T11"]
    assert hours(monitor)["10T12"] == Time(judged=30 * 70)


def test_an_hour_is_never_summed_up_again_from_the_few_checks_left_of_it():
    """An open incident keeps its newest checks, however old (docs/adr/0024)."""
    monitor = alive_from(create_monitor(interval_s=60), at("2026-11-01"))
    half_the_checks(monitor, range(10, 14))
    back_on_v0_2_0(TENTH + "10:00", TENTH + "13:00")
    Check.objects.filter(checked_at__lt=at(TENTH + "11:50")).delete()

    roll_up(TENTH + "14:00")
    estimates.fill()

    assert estimated() == ["10T10", "10T11"]
    assert set(CheckHour.objects.values_list("checks", flat=True)) == {30}


def test_an_hour_that_lost_only_invalid_checks_is_not_summed_up_again():
    monitor = alive_from(create_monitor(interval_s=60), at("2026-11-01"))
    for minute in (10, 20):
        one(monitor, f"{TENTH}10:{minute}", "invalid")
    one(monitor, TENTH + "10:30")
    one(monitor, TENTH + "11:30")
    back_on_v0_2_0(TENTH + "10:00", TENTH + "12:00")
    Check.objects.filter(outcome="invalid").delete()

    roll_up(TENTH + "13:00")
    estimates.fill()

    assert estimated() == ["10T10"]
    assert CheckHour.objects.get(hour=at(TENTH + "10:00")).invalid_checks == 2


def test_an_estimated_hour_that_is_measured_later_loses_its_mark():
    monitor = alive_from(create_monitor(interval_s=60), at("2026-11-01"))
    half_the_checks(monitor, range(10, 11))
    old_hour(monitor, TENTH + "10:00", 30)
    CheckHour.objects.update(
        judged_ms=1, down_ms=0, degraded_ms=0, maintenance_ms=0, time_estimated=True
    )
    ten = at(TENTH + "10:00")

    with connection.cursor() as cursor:
        cursor.execute(
            retention.ROLL_UP, {"start": ten, "until": ten + timedelta(hours=1)}
        )

    assert hours(monitor) == {"10T10": Time(judged=30 * 70)}
    assert estimated() == []


def test_after_a_rollback_a_slow_check_from_before_it_covers_v0_2_0s_hours():
    """v0.2.0 writes no row for an hour without a check, and this release had already
    measured the hour the check was made in."""
    slow = alive_from(create_monitor(interval_s=86_400), at("2026-11-01"))
    busy = alive_from(create_monitor(name="busy", interval_s=60), at("2026-11-01"))
    one(slow, TENTH + "09:40", "down")
    roll_up(TENTH + "11:00")
    one(busy, TENTH + "13:30")  # nothing was checked for two hours
    back_on_v0_2_0(TENTH + "11:00", TENTH + "14:00")
    roll_up(TENTH + "15:00")

    assert estimates.fill() == 0

    down = Time(judged=3600, down=3600)
    assert hours(slow) == {
        "10T09": Time(judged=1200, down=1200),
        **{f"10T{hour}": down for hour in range(10, 15)},
    }


def test_the_same_without_its_raw_check_is_estimated():
    slow = alive_from(create_monitor(interval_s=86_400), at("2026-11-01"))
    busy = alive_from(create_monitor(name="busy", interval_s=60), at("2026-11-01"))
    one(slow, TENTH + "09:40", "down")
    roll_up(TENTH + "12:00")
    Check.objects.all().delete()
    v0_2_0_sums_up(busy, at(TENTH + "12:00"), 2)

    estimates.fill()

    down = Time(judged=3600, down=3600)
    assert hours(slow) == {
        "10T09": Time(judged=1200, down=1200),
        **{f"10T{hour}": down for hour in range(10, 14)},
    }
    assert set(estimated()) == {"10T12", "10T13"}


def test_a_measured_check_covers_no_more_than_it_was_measured_to():
    """The interval was a day until 09:10. The check at 09:12 stands for a minute,
    the one at 09:05 of `gone` until its deletion: v0.2.0's hours after change neither."""
    changed = alive_from(create_monitor(interval_s=86_400), at("2026-11-01"))
    interval_changed_at(changed, 60, at(TENTH + "09:10"))
    one(changed, TENTH + "09:12")
    gone = alive_from(create_monitor(name="gone", interval_s=86_400), at("2026-11-01"))
    one(gone, TENTH + "09:05")
    deleted_at(gone, at(TENTH + "09:20"))
    restored_at(gone, at(TENTH + "09:40"))
    busy = alive_from(create_monitor(name="busy", interval_s=60), at("2026-11-01"))
    roll_up(TENTH + "10:00")
    v0_2_0_sums_up(busy, at(TENTH + "10:00"), 2)

    estimates.fill()

    assert hours(changed) == {"10T09": Time(judged=70)}
    assert hours(gone) == {"10T09": Time(judged=900)}


@pytest.mark.parametrize(
    "time",
    [
        {"judged_ms": 10},
        {"judged_ms": 10, "down_ms": 6, "degraded_ms": 5, "maintenance_ms": 0},
        {"judged_ms": 1, "down_ms": 0, "degraded_ms": 0, "maintenance_ms": 3_600_000},
        {"judged_ms": 1, "down_ms": -1, "degraded_ms": 0, "maintenance_ms": 0},
    ],
    ids=["only one", "more down than judged", "over an hour", "negative"],
)
def test_the_database_refuses_an_hour_whose_time_cannot_be(time):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        CheckHour.objects.create(
            monitor=monitor_at(60),
            hour=datetime(2026, 11, 10, 10, tzinfo=UTC),
            checks=1,
            failures=0,
            latency_buckets={},
            **time,
        )

    assert violated_constraint(refused.value) == "ck_check_hour_time"
