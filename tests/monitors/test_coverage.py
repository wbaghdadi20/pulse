"""Uptime and coverage by time (docs/adr/0065, part 2), as the uptime endpoint, the
breakdown, the status page and the report give them. The rule itself:
test_timeline.py."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from random import Random
from typing import Any

import pytest
from django.db.models import Q
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import (
    daily,
    estimates,
    report_sums,
    retention,
    services,
    state,
    status_page,
    uptime,
)
from monitors.models import HOUR_MS, Check, CheckHour, Monitor, MonitorIntervalPeriod
from monitors.uptime import Time
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import (
    alive_from,
    counted_again,
    deleted_at,
    interval_changed_at,
    moved,
    restored_at,
)
from tests.monitors.test_timeline import TENTH, alive, at, every, one
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

HOUR = timedelta(hours=1)
MINUTE_MS = 60_000


def in_window(monitor: Monitor, days: int, now: datetime) -> Time:
    return uptime.in_all(uptime.time_per_day(Q(pk=monitor.pk), days, now)[monitor.pk])


# --- the worked examples of ADR 0065 ----------------------------------------------------


def an_outage_then_a_shorter_interval() -> Monitor:
    monitor = alive(60, at("2026-11-01") - timedelta(seconds=10))
    interval_changed_at(monitor, 10, at("2026-11-11"))
    every(monitor, 60, "2026-11-01", "2026-11-10")
    every(monitor, 60, "2026-11-10", TENTH + "02:00", "down")
    every(monitor, 60, TENTH + "02:00", "2026-11-11")
    every(monitor, 10, "2026-11-11", "2026-12-01")
    return monitor


def twelve_hours_up_then_down_at_a_longer_interval() -> Monitor:
    monitor = alive(60, at("2026-11-30") - timedelta(seconds=10))
    interval_changed_at(monitor, 900, at("2026-11-30T12:00"))
    every(monitor, 60, "2026-11-30", "2026-11-30T12:00")
    every(monitor, 900, "2026-11-30T12:00", "2026-12-01", "down")
    return monitor


def one_check_in_sixty() -> Monitor:
    monitor = alive(60, at("2026-11-30"))
    every(monitor, 3600, "2026-11-30T00:00:10", "2026-12-01")
    return monitor


def deleted_for_twenty_days() -> Monitor:
    monitor = alive(60, at("2026-11-01") - timedelta(seconds=10))
    every(monitor, 60, "2026-11-01", TENTH + "12:00")
    deleted_at(monitor, at(TENTH + "12:00"))
    restored_at(monitor, at("2026-11-30T12:00"))
    every(monitor, 60, "2026-11-30T12:00:05", "2026-12-01")
    return Monitor.objects.get(pk=monitor.pk)


EXAMPLES: list[tuple[Callable[[], Monitor], dict[str, Any]]] = [
    (
        an_outage_then_a_shorter_interval,
        {
            "uptime_percent": 99.72,
            "coverage_percent": 100.0,
            "unobserved_minutes": 0.0,
            "checks": 187_200,
            "checks_due": 187_200,
            "completion_percent": 100.0,
        },
    ),
    (
        twelve_hours_up_then_down_at_a_longer_interval,
        {
            "uptime_percent": 50.0,
            "coverage_percent": 100.0,
            "unobserved_minutes": 0.0,
            "checks": 768,
            # One more at its creation, ten seconds before the first.
            "checks_due": 769,
            "completion_percent": 99.86,
        },
    ),
    (
        one_check_in_sixty,
        {
            "uptime_percent": 100.0,
            "coverage_percent": 1.94,
            "unobserved_minutes": 1411.84,
            "checks": 24,
            "checks_due": 1440,
            "completion_percent": 1.66,
        },
    ),
    (
        deleted_for_twenty_days,
        {
            "uptime_percent": 100.0,
            "coverage_percent": 100.0,
            "unobserved_minutes": 0.0,
            "checks": 14_400,
            "checks_due": 14_400,
            "completion_percent": 100.0,
        },
    ),
]


@pytest.mark.parametrize("rolled", [False, True], ids=["raw", "rolled"])
@pytest.mark.parametrize(
    ("history", "expected"), EXAMPLES, ids=[each[0].__name__ for each in EXAMPLES]
)
def test_the_uptime_and_the_breakdown_give_the_worked_examples(
    history, expected, rolled
):
    monitor = history()
    now = at("2026-12-01")
    if rolled:
        retention.roll_up(now + retention.SETTLE)

    answer = services.get_uptime(monitor, 30, now)
    broken_down = services.get_breakdown(monitor, 30, now=now)

    assert {name: answer[name] for name in expected} == expected
    assert {name: broken_down[name] for name in expected} == expected


# --- one answer everywhere --------------------------------------------------------------


@pytest.mark.parametrize("rolled", [False, True], ids=["raw", "rolled"])
def test_the_four_answers_agree_on_the_same_seven_days(rolled, monkeypatch):
    """Seven whole days, asked for at the midnight that ends them: with an outage, slow
    checks, maintenance, invalid and lost checks, an interval change and a move."""
    now = at("2026-11-11")
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(
        create_monitor(interval_s=60, team=erp, is_public=True), at("2026-11-04")
    )
    interval_changed_at(monitor, 300, at("2026-11-07T09:30"))
    moved(monitor, web.pk, at("2026-11-08T14:30"))
    every(monitor, 60, "2026-11-04T00:00:10", "2026-11-05")
    every(monitor, 60, "2026-11-05", "2026-11-05T03:00", "down")
    every(monitor, 60, "2026-11-05T03:00", "2026-11-05T09:00", "degraded")
    every(monitor, 60, "2026-11-05T09:00", "2026-11-05T11:00", maintenance=True)
    every(monitor, 60, "2026-11-05T11:00", "2026-11-05T12:00", "invalid")
    every(monitor, 60, "2026-11-06", "2026-11-07T09:30", lost=(7, 8, 9, 200))
    every(monitor, 300, "2026-11-07T09:30", "2026-11-11", lost=(40,))
    if rolled:
        retention.roll_up(now + retention.SETTLE)
    monkeypatch.setattr(report_sums, "LIVE_DAYS", 7)
    monkeypatch.setattr(status_page, "WINDOW_DAYS", 7)

    seen = services.get_uptime(monitor, 7, now)
    broken_down = services.get_breakdown(monitor, 7, per_day=True, now=now)
    (public,) = status_page.build_status_page(now)["monitors"]
    # The report's last seven days end with the 10th's last moment, not the 11th.
    report = whole_report(days=7, team=None, now=now - timedelta(microseconds=1))
    (reported,) = report["monitors"]

    for shared in ("coverage_percent", "unobserved_minutes"):
        assert seen[shared] == broken_down[shared] == public[shared] == reported[shared]
    for shared in ("checks", "checks_due", "completion_percent"):
        assert seen[shared] == broken_down[shared] == reported[shared]
    for shared in ("uptime_percent", "maintenance_percent"):
        assert seen[shared] == broken_down[shared] == public[shared]
    assert seen["uptime_percent"] == round(reported["availability_ratio"] * 100, 2)
    assert broken_down["slow_percent"] == pytest.approx(
        reported["slow_percent"], abs=0.01
    )
    assert sum(
        day["unobserved_minutes"] for day in broken_down["per_day"]
    ) == pytest.approx(seen["unobserved_minutes"], abs=0.08)
    assert reported["observed_minutes"] + reported[
        "unobserved_minutes"
    ] == pytest.approx(7 * 1440 - 120 - 10 / 60, abs=0.02)


def deleted_and_restored(monitor: Monitor, moment: datetime) -> None:
    deleted_at(monitor, moment)
    restored_at(monitor, moment + 5 * HOUR)


def checked_every_hour(monitor: Monitor, moment: datetime) -> None:
    interval_changed_at(monitor, 3600, moment)


@pytest.mark.parametrize(
    "change", [checked_every_hour, deleted_at, deleted_and_restored]
)
def test_no_later_change_moves_the_figures_of_days_gone_by(change):
    monitor = twelve_hours_up_then_down_at_a_longer_interval()
    now = at("2026-12-01")

    def report() -> Any:
        found = whole_report(month="2026-11", team=None, now=now + 24 * HOUR)
        (reported,) = found["monitors"]
        return {**reported, "deleted_at": None}

    before = report()

    change(monitor, now + HOUR)

    assert report() == before


# --- windows ----------------------------------------------------------------------------


@pytest.mark.parametrize("days", [7, 30])
def test_a_window_starts_at_the_top_of_its_first_hour_for_time_and_checks(days):
    now = at("2026-12-01T12:40")
    start = retention.start_of_hour(now - timedelta(days=days))
    monitor = alive(60)
    for offset in range(-120, 60):
        one(monitor, f"{start + timedelta(minutes=offset):%Y-%m-%dT%H:%M}", "down")

    answer = services.get_uptime(monitor, days, now)

    assert (answer["checks"], answer["uptime_percent"]) == (60, 0.0)
    assert answer["checks_due"] == days * 1440 + 40
    assert services.get_breakdown(monitor, days, now=now)["from"] == start


def test_a_new_monitor_before_its_first_check_has_nothing_to_share():
    monitor = alive(60, at(TENTH + "10:58:30"))

    just_made = services.get_uptime(monitor, 7, at(TENTH + "10:58:35"))
    later = services.get_uptime(monitor, 7, at(TENTH + "10:59:40"))

    assert just_made["uptime_percent"] is None
    assert just_made["maintenance_percent"] is None
    assert just_made["coverage_percent"] is None
    assert just_made["unobserved_minutes"] == 0.0
    assert (later["uptime_percent"], later["coverage_percent"]) == (None, 0.0)
    assert later["unobserved_minutes"] == 1.0


def test_all_in_maintenance_leaves_nothing_to_judge():
    monitor = alive(60, at(TENTH + "10:00"))
    every(monitor, 60, TENTH + "10:00:10", TENTH + "11:00", "down", maintenance=True)

    answer = services.get_uptime(monitor, 7, at(TENTH + "11:00"))

    assert (answer["uptime_percent"], answer["coverage_percent"]) == (None, None)
    assert (answer["maintenance_percent"], answer["checks"]) == (100.0, 60)


def test_coverage_is_100_only_when_all_of_the_time_was_observed():
    monitor = alive(60, at("2026-11-01") - timedelta(seconds=10))
    every(monitor, 60, "2026-11-01", "2026-12-01", lost=(700,))

    answer = services.get_uptime(monitor, 30, at("2026-12-01"))

    assert answer["coverage_percent"] == 99.99
    assert answer["unobserved_minutes"] == 0.84  # 50 s, rounded up


def test_checks_more_than_were_due_are_100_percent_of_them():
    monitor = alive(3600, at(TENTH + "10:00"))
    every(monitor, 60, TENTH + "10:01", TENTH + "11:00")

    answer = services.get_uptime(monitor, 7, at(TENTH + "11:00"))

    assert (answer["checks_due"], answer["completion_percent"]) == (1, 100.0)


# --- hours of the release before, until the hourly job measures them ------------------


def test_an_hour_not_measured_yet_is_shared_by_its_checks():
    monitor = alive(60, at(TENTH + "10:30"))
    CheckHour.objects.create(
        monitor=monitor,
        hour=at(TENTH + "10:00"),
        checks=16,
        failures=5,
        degraded=2,
        maintenance_checks=4,
        maintenance_failures=1,
        invalid_checks=4,
        latency_buckets={"48": 16},
    )
    now = at(TENTH + "11:00")
    half_an_hour = 30 * MINUTE_MS - 10_000

    not_yet = in_window(monitor, 1, now)
    estimates.fill()

    assert not_yet == Time(
        eligible_ms=half_an_hour - half_an_hour * 4 // 20,
        maintenance_ms=half_an_hour * 4 // 20,
        judged_ms=half_an_hour * 16 // 20 - half_an_hour * 4 // 20,
        degraded_ms=half_an_hour * 2 // 20,
        down_ms=half_an_hour * 4 // 20,
        checks_due=30,
    )
    assert in_window(monitor, 1, now) == not_yet


def test_a_share_never_covers_more_than_the_monitor_was_monitored_for():
    """Deleted and restored within the hour: only its estimate knows of the gap."""
    monitor = alive(60, at(TENTH + "09:00"))
    deleted_at(monitor, at(TENTH + "10:10"))
    restored_at(monitor, at(TENTH + "10:40"))
    for hour in ("09:00", "10:00"):
        CheckHour.objects.create(
            monitor=monitor,
            hour=at(TENTH + hour),
            checks=30,
            failures=0,
            latency_buckets={"48": 30},
        )

    answer = services.get_uptime(
        Monitor.objects.get(pk=monitor.pk), 7, at(TENTH + "11:00")
    )

    assert (answer["coverage_percent"], answer["unobserved_minutes"]) == (100.0, 0.0)


# --- who is read, and at what cost ------------------------------------------------------


def test_time_is_read_for_the_monitors_asked_for_only():
    mine, other = (
        alive_from(create_monitor(name=name), at("2026-11-01")) for name in ("a", "b")
    )
    for monitor in (mine, other):
        one(monitor, TENTH + "10:00")

    read = uptime.time_per_day(Q(pk=mine.pk), 7, at(TENTH + "11:00"))

    assert set(read) == {mine.pk}


@pytest.mark.parametrize("interval_s", [10, 30, 60, 61, 1_200, 1_201, 3_600, 86_400])
def test_the_sql_form_of_the_freshness_limit_is_the_same_rule(interval_s):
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
    now = timezone.now()
    alive_from(monitor, now - timedelta(days=40))
    Check.objects.bulk_create(
        Check(
            monitor=monitor, checked_at=now - hour * HOUR, outcome="up", latency_ms=10
        )
        for hour in range(1, hours + 1)
    )

    # SET search_path, the caller, the monitor, how far the roll-up got, the
    # checks, whether an hour waits for its estimate, the time
    with django_assert_num_queries(7):
        response = api.get(f"/monitors/{monitor.pk}/uptime/?days=30")

    assert response.status_code == 200
    assert response.json()["checks"] == hours


def test_the_status_page_shows_each_public_monitors_time():
    shop = alive_from(
        create_monitor(name="shop", interval_s=60, is_public=True), at("2026-11-09")
    )
    every(shop, 60, "2026-11-09T00:00:10", "2026-11-09T12:00", "down")
    every(shop, 60, "2026-11-09T12:00:10", "2026-11-10")

    (entry,) = status_page.build_status_page(at("2026-11-11"))["monitors"]

    assert entry["id"] == shop.pk
    # The first half starts after the grace; the second stands ten seconds longer.
    assert entry["uptime_percent"] == 50.01
    assert entry["coverage_percent"] == 50.0
    # the second day, less what its last check of the first still stands for
    assert entry["unobserved_minutes"] == 1439.67
    assert "checks_due" not in entry and "completion_percent" not in entry


def test_a_private_monitors_time_is_never_read_for_the_page(monkeypatch):
    now = datetime(2026, 12, 10, tzinfo=UTC)
    shop = create_monitor(name="shop", is_public=True)
    create_monitor(name="private")
    Monitor.objects.update(created_at=now - timedelta(days=2))
    asked = []
    read = uptime.time_in_all

    def spy(of, days, at):
        found = read(of, days, at)
        asked.append(set(found))
        return found

    monkeypatch.setattr(uptime, "time_in_all", spy)

    page = status_page.build_status_page(now)

    assert asked == [{shop.pk}]
    assert [entry["id"] for entry in page["monitors"]] == [shop.pk]
    assert page["monitors"][0]["unobserved_minutes"] < 2 * 24 * HOUR_MS


@pytest.mark.parametrize("interval_s", [3600, 21_600, 86_400])
def test_a_slow_monitor_reads_the_same_before_and_after_the_upgrades_first_runs(
    interval_s,
):
    """Its check covers the hours after it, from the first request on."""
    now = at("2026-12-01")
    monitor = alive(interval_s, now - timedelta(days=95))
    MonitorIntervalPeriod.objects.update(since=now)
    counted_again()
    CheckHour.objects.bulk_create(
        CheckHour(
            monitor=monitor,
            hour=now - timedelta(hours=1, seconds=n * interval_s),
            checks=1,
            failures=int(n % 10 == 3),
            latency_buckets={"48": 1},
        )
        for n in range(90 * 86_400 // interval_s)
    )
    windows = (7, 30, 90)
    before = [in_window(monitor, days, now) for days in windows]

    for _ in range(3):
        assert estimates.fill()
        assert [in_window(monitor, days, now) for days in windows] == before

    assert estimates.first_missing() is None
    for time in before:
        assert time.coverage is not None and time.coverage > Fraction(98, 100)


def test_a_slow_monitor_reads_the_same_alone_and_beside_others_after_a_rollback():
    """Its one check, measured before the rollback, covers the day after it. v0.2.0
    wrote no row for those hours: only the other monitor has hours waiting."""
    now = at(TENTH + "20:00")
    slow, busy = (
        alive_from(create_monitor(name=name, interval_s=interval_s), at("2026-11-07"))
        for name, interval_s in (("slow", 86_400), ("busy", 60))
    )
    for days in (3, 2, 1):
        one(slow, f"{(now - timedelta(days=days)).date()}T09:30")
    one(slow, TENTH + "09:30")
    retention.roll_up(at(TENTH + "10:30"))
    CheckHour.objects.bulk_create(
        CheckHour(
            monitor=busy,
            hour=at(TENTH + f"{hour}:00"),
            checks=60,
            failures=0,
            latency_buckets={},
        )
        for hour in range(10, 20)
    )

    alone = in_window(slow, 7, now)
    together = uptime.in_all(uptime.time_per_day(Q(), 7, now)[slow.pk])

    assert alone == together
    while estimates.fill():
        pass
    assert in_window(slow, 7, now) == alone


def rows_of_v0_2_0(random: Random, first: datetime, hours: int) -> None:
    """At random hours, more or fewer for each monitor."""
    for monitor in Monitor.objects.all():
        chance = random.choice([0.05, 0.3, 1])
        for hour in range(hours):
            if random.random() < chance:
                made = random.randrange(1, 9)
                down = random.randrange(made + 1)
                CheckHour.objects.create(
                    monitor=monitor,
                    hour=first + timedelta(hours=hour),
                    checks=made,
                    failures=down,
                    degraded=random.randrange(made - down + 1),
                    invalid_checks=random.randrange(3),
                    latency_buckets={},
                )


@hypothesis_settings(max_examples=40, deadline=None)
@given(seed=st.integers(0, 2**32), first_upgrade=st.integers(0, 6 * 24))
def test_whatever_v0_2_0_summed_up_a_read_gives_what_the_job_will_store(
    seed, first_upgrade
):
    """Six days of hours, at any interval, with changes and deletions; those before
    `first_upgrade` got their time then, and a rollback added the others. Read at once,
    and after each run of a day's hours."""
    random = Random(seed)
    Monitor.objects.all().delete()
    MonitorIntervalPeriod.objects.all().delete()
    start, now = at("2026-11-04"), at("2026-11-10")
    for name in ("one", "two"):
        interval_s = random.choice([60, 1800, 3600, 5400, 21_600, 86_400])
        monitor = alive_from(
            create_monitor(name=name, interval_s=interval_s),
            start - timedelta(minutes=random.randrange(-3000, 6000)),
        )
        clock = start + timedelta(minutes=random.randrange(3100, 4000))
        for _ in range(random.randrange(4)):
            if random.random() < 0.5:
                others = [s for s in (60, 7200, 43_200) if s != interval_s]
                interval_s = random.choice(others)
                interval_changed_at(monitor, interval_s, clock)
            else:
                deleted_at(monitor, clock)
                clock += timedelta(minutes=random.randrange(1, 900))
                restored_at(monitor, clock)
            clock += timedelta(minutes=random.randrange(1, 900))
    rows_of_v0_2_0(random, start, first_upgrade)
    while estimates.fill():
        pass
    rows_of_v0_2_0(random, start + timedelta(hours=first_upgrade), 144 - first_upgrade)

    def read() -> list[Any]:
        some_days = daily.figures(date(2026, 11, 7), date(2026, 11, 8), now)
        together = uptime.time_per_day(Q(), 7, now)
        for pk in Monitor.objects.values_list("pk", flat=True):
            alone = uptime.time_per_day(Q(pk=pk), 7, now)
            assert alone.get(pk) == together.get(pk)
        assert uptime.time_in_all(Q(), 7, now) == {
            pk: uptime.in_all(days) for pk, days in together.items()
        }
        return [
            together,
            uptime.time_per_day(Q(), 2, now),
            [day.time for day in some_days],
        ]

    before = read()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(estimates, "PER_RUN", timedelta(days=1))
        while estimates.fill():
            assert read() == before
