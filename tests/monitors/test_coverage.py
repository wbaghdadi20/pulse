"""Coverage: how much of a window Pulse had a recent result for, beside uptime.
Missing hours are reported, never counted as up."""

from datetime import UTC, datetime, timedelta

import pytest
from django.db.models import Q
from django.utils import timezone

from monitors import retention, services, state, status_page, uptime
from monitors.models import Check, Monitor
from monitors.uptime import Coverage
from tests.conftest import create_monitor

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def made(created: datetime, **fields) -> Monitor:
    monitor = create_monitor(**fields)
    Monitor.objects.filter(pk=monitor.pk).update(created_at=created)
    monitor.refresh_from_db()
    return monitor


def checked(
    monitor: Monitor, at: datetime, *, outcome: str = "up", maintenance: bool = False
) -> None:
    Check.objects.create(
        monitor=monitor,
        checked_at=at,
        outcome=outcome,
        status_code=200 if outcome != "down" else 500,
        latency_ms=10,
        during_maintenance=maintenance,
    )


def over(monitor: Monitor, window: uptime.Window, now: datetime = NOW) -> Coverage:
    days = uptime.coverage(Q(pk=monitor.pk), window.start, now).get(monitor.pk, {})
    return sum(days.values(), Coverage(0, 0, 0))


def last_day(now: datetime = NOW) -> uptime.Window:
    return uptime.Window(now - timedelta(days=1))


def four_good_hours_then_twenty_silent(**fields) -> Monitor:
    monitor = made(NOW - timedelta(days=2), interval_s=60, **fields)
    for hour in range(4):
        for minute in range(0, 60, 15):
            checked(
                monitor,
                NOW - timedelta(days=1) + hour * HOUR + minute * timedelta(minutes=1),
            )
    return monitor


def test_four_good_hours_and_twenty_silent_ones_are_not_a_full_day(db):
    monitor = four_good_hours_then_twenty_silent()

    coverage = over(monitor, last_day())
    summary = uptime.summarise(
        uptime.totals(Q(monitor=monitor), 1, NOW).get(monitor.pk), coverage
    )

    assert coverage == Coverage(counted=24, maintenance=0, covered=4)
    assert summary["uptime_percent"] == 100
    assert (summary["coverage_percent"], summary["hours_without_checks"]) == (16.67, 20)


def test_the_uptime_endpoint_counts_every_silent_hour_since_creation(db):
    monitor = four_good_hours_then_twenty_silent()

    answer = services.get_uptime(monitor, 7, NOW)

    # Created two days ago, on the hour: that hour and the current one are not
    # covered, so they do not count yet; the other 47 do.
    assert answer["uptime_percent"] == 100
    assert (answer["coverage_percent"], answer["hours_without_checks"]) == (8.51, 43)


def test_a_daily_monitor_checked_once_a_day_is_fully_covered(db):
    monitor = made(NOW - timedelta(days=10), interval_s=86_400)
    for day in range(1, 9):
        checked(monitor, NOW - day * timedelta(days=1) + 12 * HOUR)

    coverage = over(monitor, uptime.Window(NOW - timedelta(days=7)))

    assert coverage.covered == coverage.counted == 7 * 24 + 1


def test_an_hourly_monitor_drifting_across_hour_boundaries_is_fully_covered(db):
    now = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    monitor = made(now - 2 * HOUR, interval_s=3_600)
    checked(monitor, datetime(2026, 12, 10, 10, 59, 58, tzinfo=UTC))
    checked(monitor, datetime(2026, 12, 10, 12, 0, 5, tzinfo=UTC))

    assert over(monitor, last_day(now), now) == Coverage(3, 0, 3)


def test_an_hour_wholly_in_maintenance_leaves_both_sides(db):
    monitor = made(NOW - timedelta(days=2), interval_s=60)
    wholly = NOW - 10 * HOUR
    checked(monitor, wholly + timedelta(minutes=5), maintenance=True)
    checked(monitor, wholly + timedelta(minutes=35), maintenance=True)
    partly = NOW - 5 * HOUR
    checked(monitor, partly + timedelta(minutes=5), maintenance=True)
    checked(monitor, partly + timedelta(minutes=35))

    assert over(monitor, last_day()) == Coverage(counted=23, maintenance=1, covered=1)


def test_the_creation_and_current_hours_count_only_once_covered(db):
    now = NOW + 30 * timedelta(minutes=1)
    new = made(now - timedelta(minutes=20), interval_s=60)

    assert over(new, last_day(now), now) == Coverage(0, 0, 0)
    summary = uptime.summarise(None, Coverage(0, 0, 0))
    assert (summary["coverage_percent"], summary["hours_without_checks"]) == (None, 0)

    checked(new, now - timedelta(minutes=5))
    assert over(new, last_day(now), now) == Coverage(1, 0, 1)


def test_a_monitor_never_checked_for_a_whole_day_is_not_covered_at_all(db):
    monitor = made(NOW - timedelta(days=2), interval_s=60)

    summary = uptime.summarise(None, over(monitor, last_day()))

    assert summary["uptime_percent"] is None
    assert (summary["coverage_percent"], summary["hours_without_checks"]) == (0, 24)


def test_hours_summed_up_and_raw_checks_give_the_same_coverage(db):
    monitor = made(NOW - timedelta(days=3), interval_s=60)
    for hours_ago in (30, 29, 20, 3, 2):
        checked(monitor, NOW - hours_ago * HOUR + timedelta(minutes=10))
    window = uptime.Window(NOW - timedelta(days=2))
    from_raw = over(monitor, window)

    retention.roll_up(NOW - 2 * HOUR)  # sums every hour up to 2 hours ago

    assert retention.rolled_up_until() is not None
    assert over(monitor, window) == from_raw == Coverage(48, 0, 5)


def test_coverage_reads_only_the_monitors_asked_for(db):
    mine = four_good_hours_then_twenty_silent(name="mine")
    other = made(NOW - timedelta(days=2), name="other", interval_s=60)
    for hour in range(24):
        checked(other, NOW - timedelta(days=1) + hour * HOUR)

    assert set(uptime.coverage(Q(pk=mine.pk), last_day().start, NOW)) == {mine.pk}


@pytest.mark.parametrize("interval_s", [10, 30, 60, 61, 1_200, 1_201, 3_600, 86_400])
def test_the_sql_form_of_the_freshness_limit_is_the_same_rule(db, interval_s):
    monitor = create_monitor(interval_s=interval_s, timeout_s=5)

    limit_s = (
        Monitor.objects.filter(pk=monitor.pk)
        .annotate(limit_s=state.freshness_limit_s())
        .values_list("limit_s", flat=True)
        .get()
    )

    assert timedelta(seconds=limit_s) == state.freshness_limit(monitor)


@pytest.mark.parametrize("hours", [1, 300])
def test_the_uptime_endpoint_takes_the_same_queries_whatever_the_hours_checked(
    api, monitor, django_assert_num_queries, hours
):
    Monitor.objects.filter(pk=monitor.pk).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    for hour in range(1, hours + 1):
        checked(monitor, timezone.now() - hour * HOUR)

    # SET search_path, the caller, the monitor, how far the roll-up got, the
    # checks, coverage
    with django_assert_num_queries(6):
        response = api.get(f"/monitors/{monitor.pk}/uptime/?days=30")

    assert response.status_code == 200
    assert response.json()["hours_without_checks"] == 30 * 24 - 1 - hours


def test_the_status_page_shows_each_public_monitors_coverage(db):
    shop = four_good_hours_then_twenty_silent(name="shop", is_public=True)

    (entry,) = status_page.build_status_page(NOW)["monitors"]

    assert entry["id"] == shop.pk
    assert entry["uptime_percent"] == 100
    assert (entry["coverage_percent"], entry["hours_without_checks"]) == (8.51, 43)


def test_a_private_monitors_coverage_is_never_read_for_the_page(db, monkeypatch):
    four_good_hours_then_twenty_silent(name="shop", is_public=True)
    four_good_hours_then_twenty_silent(name="private")
    asked = []
    read = uptime.coverage

    def spy(of, since, now):
        found = read(of, since, now)
        asked.append(set(found))
        return found

    monkeypatch.setattr(uptime, "coverage", spy)

    page = status_page.build_status_page(NOW)

    shop = Monitor.objects.get(name="shop")
    assert asked == [{shop.pk}]
    assert [entry["id"] for entry in page["monitors"]] == [shop.pk]
