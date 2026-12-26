"""Data retention: hours summed up into check_hours, raw checks deleted after their
keep, and uptime that still adds up once they are gone."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from hypothesis import example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import latency, retention, rollup, status_page, tasks, uptime
from monitors.models import Check, CheckHour, Incident, Monitor
from monitors.serializers import UPTIME_WINDOWS_DAYS
from tests.conftest import another_checked_lately, create_monitor, mark_deleted

pytestmark = pytest.mark.django_db

# Half past twelve: the hour from 12:00 is still running, the one from 11:00 is over.
NOW = datetime(2026, 11, 10, 12, 30, tzinfo=UTC)
ELEVEN = datetime(2026, 11, 10, 11, 0, tzinfo=UTC)


def add_check(
    monitor: Monitor,
    at: datetime,
    *,
    outcome: str = "up",
    latency_ms: int = 100,
    during_maintenance: bool = False,
) -> Check:
    down = outcome == "down"
    return Check.objects.create(
        monitor=monitor,
        checked_at=at,
        outcome=outcome,
        status_code=500 if down else 200,
        latency_ms=latency_ms,
        error_type="wrong_status" if down else None,
        during_maintenance=during_maintenance,
    )


def hours_of(monitor: Monitor) -> list[tuple[datetime, int, int, dict[str, int]]]:
    return list(
        CheckHour.objects.filter(monitor=monitor)
        .order_by("hour")
        .values_list("hour", "checks", "failures", "latency_buckets")
    )


# The bucket a latency of 100 ms is counted in (monitors/latency.py), as stored.
B100 = "48"


# --- rolling up ---------------------------------------------------------------------


def test_an_hour_becomes_one_row_with_its_count_failures_and_latencies(monitor):
    add_check(monitor, ELEVEN + timedelta(minutes=5), latency_ms=100)
    add_check(monitor, ELEVEN + timedelta(minutes=25), latency_ms=101)
    add_check(monitor, ELEVEN + timedelta(minutes=35), latency_ms=200)
    add_check(monitor, ELEVEN + timedelta(minutes=45), outcome="down", latency_ms=300)

    assert retention.roll_up(NOW) == 1

    assert hours_of(monitor) == [(ELEVEN, 4, 1, {B100: 2, "55": 1, "59": 1})]


def outcome_counts(monitor: Monitor) -> list[tuple[int, ...]]:
    return list(
        CheckHour.objects.filter(monitor=monitor)
        .order_by("hour")
        .values_list(
            "checks",
            "failures",
            "degraded",
            "maintenance_checks",
            "maintenance_failures",
            "maintenance_degraded",
        )
    )


def test_an_hour_counts_its_outcomes_and_its_checks_in_maintenance(monitor):
    marks = [False, False, False, True, True, True, True]
    outcomes = ["up", "degraded", "down", "up", "degraded", "down", "down"]
    for minute, (outcome, marked) in enumerate(zip(outcomes, marks, strict=True)):
        add_check(
            monitor,
            ELEVEN + timedelta(minutes=minute),
            outcome=outcome,
            during_maintenance=marked,
        )

    retention.roll_up(NOW)

    # checks, down, degraded; in maintenance: checks, down, degraded
    assert outcome_counts(monitor) == [(7, 3, 2, 4, 2, 1)]


def test_rolling_the_same_hour_up_twice_gives_the_same_counts(monitor, monkeypatch):
    add_check(monitor, ELEVEN, outcome="degraded", during_maintenance=True)
    add_check(monitor, ELEVEN + timedelta(minutes=1), outcome="down")
    retention.roll_up(NOW)
    monkeypatch.setattr(retention, "rolled_up_until", lambda: None)

    retention.roll_up(NOW)

    assert outcome_counts(monitor) == [(2, 1, 1, 1, 0, 1)]


def add_answer(
    monitor: Monitor,
    at: datetime,
    *,
    code: int | None,
    cause: str | None = None,
    outcome: str = "up",
    latency_ms: int = 100,
) -> Check:
    """A check with this status code; down whenever it has a cause."""
    return Check.objects.create(
        monitor=monitor,
        checked_at=at,
        outcome="down" if cause else outcome,
        status_code=code,
        latency_ms=latency_ms,
        error_type=cause,
    )


def breakdown_of(monitor: Monitor) -> list[tuple[dict[str, int], ...]]:
    return list(
        CheckHour.objects.filter(monitor=monitor)
        .order_by("hour")
        .values_list("status_counts", "error_counts", "passing_latency_buckets")
    )


def test_an_hour_counts_each_code_each_cause_and_the_latencies_of_correct_answers(
    monitor,
):
    answers: list[dict[str, Any]] = [
        {"code": 200, "latency_ms": 100},
        {"code": 200, "latency_ms": 101},
        {"code": 200, "latency_ms": 900, "outcome": "degraded"},
        {"code": 503, "cause": "wrong_status", "latency_ms": 40},
        {"code": 503, "cause": "wrong_status", "latency_ms": 41},
        {"code": 999, "cause": "wrong_status", "latency_ms": 30},
        {"code": None, "cause": "timeout", "latency_ms": 5000},
        {"code": 200, "cause": "timeout", "latency_ms": 6000},  # after timeout_s
    ]
    for minute, answer in enumerate(answers):
        add_answer(monitor, ELEVEN + timedelta(minutes=minute), **answer)

    retention.roll_up(NOW)

    assert breakdown_of(monitor) == [
        (
            {"200": 4, "503": 2, "999": 1},
            {"wrong_status": 3, "timeout": 2},
            {B100: 2, "71": 1},
        )
    ]


def test_an_hour_with_no_answer_has_causes_and_no_code_or_correct_latency(monitor):
    add_answer(monitor, ELEVEN, code=None, cause="timeout", latency_ms=5000)
    add_answer(
        monitor, ELEVEN + timedelta(minutes=1), code=None, cause="dns", latency_ms=3
    )

    retention.roll_up(NOW)

    assert breakdown_of(monitor) == [({}, {"timeout": 1, "dns": 1}, {})]
    assert hours_of(monitor) == [(ELEVEN, 2, 2, {"89": 1, "11": 1})]


def test_an_hour_of_correct_answers_has_no_cause(monitor):
    add_answer(monitor, ELEVEN, code=204)
    add_answer(monitor, ELEVEN + timedelta(minutes=1), code=301)

    retention.roll_up(NOW)

    assert breakdown_of(monitor) == [({"204": 1, "301": 1}, {}, {B100: 2})]


def test_rolling_an_hour_up_again_replaces_its_breakdown(monitor, monkeypatch):
    """Whatever the row held before, running the roll-up over its hour again
    replaces it, and running it once more changes nothing."""
    add_answer(monitor, ELEVEN, code=200)
    add_answer(monitor, ELEVEN + timedelta(minutes=1), code=503, cause="wrong_status")
    CheckHour.objects.create(
        monitor=monitor,
        hour=ELEVEN,
        checks=9,
        failures=9,
        latency_buckets={"60": 9},
        passing_latency_buckets={"60": 9},
        status_counts={"500": 9},
        error_counts={"dns": 9},
    )
    monkeypatch.setattr(retention, "rolled_up_until", lambda: None)

    for _ in range(2):
        assert retention.roll_up(NOW) == 1

        assert breakdown_of(monitor) == [
            ({"200": 1, "503": 1}, {"wrong_status": 1}, {B100: 1})
        ]
        assert hours_of(monitor) == [(ELEVEN, 2, 1, {B100: 2})]


def test_each_monitor_and_each_hour_gets_its_own_row(monitor):
    other = create_monitor(name="other")
    ten = ELEVEN - timedelta(hours=1)
    add_check(monitor, ten)
    add_check(monitor, ELEVEN)
    add_check(monitor, ELEVEN + timedelta(minutes=59, seconds=59))
    add_check(other, ELEVEN, outcome="down")

    assert retention.roll_up(NOW) == 3

    assert hours_of(monitor) == [(ten, 1, 0, {B100: 1}), (ELEVEN, 2, 0, {B100: 2})]
    assert hours_of(other) == [(ELEVEN, 1, 1, {B100: 1})]


def test_the_hour_still_running_is_left_alone(monitor):
    add_check(monitor, NOW - timedelta(minutes=20))

    assert retention.roll_up(NOW) == 0
    assert hours_of(monitor) == []


def test_an_hour_is_summed_up_only_once_it_has_been_over_for_five_minutes(monitor):
    """A check that started at 11:59:59 is saved a moment after twelve."""
    add_check(monitor, ELEVEN + timedelta(minutes=59))
    twelve = ELEVEN + timedelta(hours=1)

    assert retention.roll_up(twelve + timedelta(minutes=4, seconds=59)) == 0
    assert retention.roll_up(twelve + timedelta(minutes=5)) == 1


def test_with_no_checks_there_is_nothing_to_do():
    assert retention.roll_up(NOW) == 0
    assert retention.rolled_up_until() is None


def test_rolling_up_again_changes_nothing(monitor):
    add_check(monitor, ELEVEN)
    retention.roll_up(NOW)

    assert retention.roll_up(NOW) == 0
    assert hours_of(monitor) == [(ELEVEN, 1, 0, {B100: 1})]


def test_the_next_run_carries_on_after_the_last_hour_summed_up(monitor):
    add_check(monitor, ELEVEN)
    retention.roll_up(NOW)
    twelve = ELEVEN + timedelta(hours=1)
    add_check(monitor, twelve + timedelta(minutes=40), outcome="down")

    assert retention.rolled_up_until() == twelve
    assert retention.roll_up(NOW + timedelta(hours=1)) == 1

    assert hours_of(monitor) == [(ELEVEN, 1, 0, {B100: 1}), (twelve, 1, 1, {B100: 1})]
    assert retention.rolled_up_until() == twelve + timedelta(hours=1)


def test_two_runs_over_the_same_hours_leave_one_row_each(monitor, monkeypatch):
    """Two workers that both start from the same place: the second one's rows
    replace the first one's instead of failing or doubling the counts."""
    add_check(monitor, ELEVEN)
    add_check(monitor, ELEVEN + timedelta(minutes=1), outcome="down")
    retention.roll_up(NOW)
    monkeypatch.setattr(retention, "rolled_up_until", lambda: None)

    assert retention.roll_up(NOW) == 1

    assert hours_of(monitor) == [(ELEVEN, 2, 1, {B100: 2})]


def test_hours_are_cut_in_utc_whatever_zone_the_time_was_given_in(monitor):
    india = timezone.get_fixed_timezone(330)  # UTC+5:30: its hours start at :30 UTC
    add_check(monitor, datetime(2026, 11, 10, 16, 45, tzinfo=india))  # 11:15 UTC

    retention.roll_up(NOW)

    assert hours_of(monitor) == [(ELEVEN, 1, 0, {B100: 1})]
    assert retention.start_of_hour(datetime(2026, 11, 10, 16, 45, tzinfo=india)) == (
        ELEVEN
    )


def test_deleting_a_monitor_deletes_its_hours(monitor):
    add_check(monitor, ELEVEN)
    retention.roll_up(NOW)

    monitor.delete()

    assert not CheckHour.objects.exists()


# --- deleting raw checks ------------------------------------------------------------


def test_checks_past_their_keep_are_deleted_once_their_hour_is_summed_up(monitor):
    old = add_check(monitor, NOW - timedelta(days=8))
    recent = add_check(monitor, NOW - timedelta(days=6))
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 1

    assert list(Check.objects.values_list("pk", flat=True)) == [recent.pk]
    assert CheckHour.objects.filter(
        hour=retention.start_of_hour(old.checked_at)
    ).exists()


def test_the_keep_ends_at_the_top_of_an_hour(monitor):
    """Seven days before 12:30 is 12:30. The checks from 12:00 on are kept, so a
    7-day window never finds part of its first hour gone."""
    week_ago = NOW - timedelta(days=7)
    add_check(monitor, week_ago - timedelta(minutes=31))  # 11:59
    kept = add_check(monitor, week_ago - timedelta(minutes=30))  # 12:00
    another_checked_lately(NOW)
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 1

    assert list(monitor.checks.values_list("pk", flat=True)) == [kept.pk]


def test_nothing_is_deleted_before_anything_is_summed_up(monitor):
    add_check(monitor, NOW - timedelta(days=30))

    assert retention.prune(NOW) == 0
    assert Check.objects.count() == 1


def test_a_check_whose_hour_is_not_summed_up_yet_is_never_deleted(monitor):
    """The roll-up stopped ten days ago. Checks since then are past their keep,
    but they are the only record of their hours, and those of the day before it
    stopped may stand for part of the first of them."""
    add_check(monitor, NOW - timedelta(days=12))
    day_before = add_check(monitor, NOW - timedelta(days=10, hours=5))
    retention.roll_up(NOW - timedelta(days=10))
    unsummed = add_check(monitor, NOW - timedelta(days=9))

    assert retention.prune(NOW) == 1

    assert set(Check.objects.values_list("pk", flat=True)) == {
        day_before.pk,
        unsummed.pk,
    }


def test_the_check_a_daily_monitor_still_stands_on_is_kept(settings):
    """With one day of raw checks, the check of yesterday 10:00:05 stands until
    10:00:15 today: the hour from 10:00 needs it when it is summed up."""
    settings.PULSE_RAW_CHECK_DAYS = 1
    monitor = create_monitor(interval_s=86_400)
    ten = ELEVEN - timedelta(hours=1)
    longest = timedelta(seconds=86_410)
    needed = add_check(monitor, ten - longest)
    add_check(monitor, ten - longest - timedelta(microseconds=1))
    another_checked_lately(ten + timedelta(minutes=10))
    retention.roll_up(ten + timedelta(minutes=10))

    assert retention.rolled_up_until() == ten
    assert retention.prune(ten + timedelta(minutes=10)) == 1

    assert list(monitor.checks.values_list("pk", flat=True)) == [needed.pk]


def test_a_prune_keeps_the_last_days_checks_and_an_open_incidents(settings):
    """The next hour needs those of the 86,410 s before it, the incident its newest
    two, however old; a check of a second before both is needed by neither."""
    settings.PULSE_RAW_CHECK_DAYS = 1
    ten = ELEVEN - timedelta(hours=1)
    daily, down = create_monitor(interval_s=86_400), create_monitor(name="down")
    last_day = add_check(daily, ten - timedelta(seconds=86_410))
    add_check(daily, ten - timedelta(seconds=86_411))
    old = [
        add_check(down, ten - timedelta(days=3, minutes=n), outcome="down")
        for n in range(3)
    ]
    Incident.objects.create(monitor=down, recovery_passes=2)
    another_checked_lately(ten + timedelta(minutes=10))
    retention.roll_up(ten + timedelta(minutes=10))

    assert retention.prune(ten + timedelta(minutes=10)) == 2

    kept = Check.objects.filter(monitor__in=[daily, down])
    assert set(kept) == {last_day, old[0], old[1]}


def test_the_keep_is_a_setting(monitor, settings):
    settings.PULSE_RAW_CHECK_DAYS = 2
    add_check(monitor, NOW - timedelta(days=3))
    add_check(monitor, NOW - timedelta(days=1))
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 1


def test_deleting_old_checks_reads_none_of_them(monitor):
    for minute in range(3):
        add_check(monitor, NOW - timedelta(days=8, minutes=minute))
    another_checked_lately(NOW)
    retention.roll_up(NOW)

    with CaptureQueriesContext(connection) as queries:
        assert retention.prune(NOW) == 3

    rolled_up_until, delete = [query["sql"] for query in queries]
    assert rolled_up_until.startswith('SELECT "check_hours"."hour"'), rolled_up_until
    assert "DELETE FROM checks" in delete, delete


OLD = NOW - timedelta(days=8)


def left(monitor: Monitor) -> list[datetime]:
    return list(
        Check.objects.filter(monitor=monitor)
        .order_by("checked_at")
        .values_list("checked_at", flat=True)
    )


def test_the_newest_checks_an_open_incident_needs_are_kept_until_it_ends(monitor):
    """Three passes end it. An invalid check is no pass: it does not take the place
    of one."""
    for minute in range(6):
        add_check(monitor, OLD + timedelta(minutes=minute))
    add_check(monitor, OLD + timedelta(minutes=6), outcome="invalid")
    incident = Incident.objects.create(monitor=monitor, recovery_passes=3)
    another_checked_lately(NOW)
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 4
    assert left(monitor) == [OLD + timedelta(minutes=m) for m in (3, 4, 5)]

    Incident.objects.filter(pk=incident.pk).update(resolved_at=NOW)
    assert retention.prune(NOW) == 3
    assert left(monitor) == []


def test_an_open_incident_of_the_previous_release_keeps_the_newest_m_checks(
    monitor, settings
):
    settings.PULSE_OK_THRESHOLD = 2
    for minute in range(5):
        add_check(monitor, OLD + timedelta(minutes=minute))
    Incident.objects.create(monitor=monitor)
    another_checked_lately(NOW)
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 3


def test_an_open_incident_keeps_no_other_monitors_checks(monitor, globex):
    other = create_monitor(name="other")
    for minute in range(5):
        add_check(monitor, OLD + timedelta(minutes=minute))
        add_check(other, OLD + timedelta(minutes=minute))
    Incident.objects.create(monitor=monitor, recovery_passes=2)
    another_checked_lately(NOW)
    retention.roll_up(NOW)
    with globex:
        theirs = create_monitor(contact=None, name="theirs")
        add_check(theirs, OLD)
        another_checked_lately(NOW)
        retention.roll_up(NOW)
        assert retention.prune(NOW) == 1

    assert retention.prune(NOW) == 8
    assert len(left(monitor)) == 2
    assert left(other) == []


def test_ten_days_of_codes_and_causes_outlive_the_raw_checks(monitor):
    for day in range(1, 11):
        at = NOW - timedelta(days=day)
        add_answer(monitor, at, code=200)
        add_answer(monitor, at + timedelta(minutes=1), code=503, cause="wrong_status")
        add_answer(
            monitor,
            at + timedelta(minutes=2),
            code=None,
            cause="timeout",
            latency_ms=5000,
        )
    retention.roll_up(NOW)

    assert retention.prune(NOW) == 9  # days 8, 9 and 10

    assert breakdown_of(monitor) == 10 * [
        ({"200": 1, "503": 1}, {"wrong_status": 1, "timeout": 1}, {B100: 1})
    ]
    assert {(checks, failures) for _, checks, failures, _ in hours_of(monitor)} == {
        (3, 2)
    }


# --- deleting old hours -------------------------------------------------------------


def test_hours_older_than_any_window_reads_are_deleted(monitor):
    add_check(monitor, NOW - timedelta(days=91, hours=1))
    kept = add_check(monitor, NOW - timedelta(days=91))
    retention.roll_up(NOW)

    assert retention.forget(NOW) == 1

    assert [hour for hour, *_ in hours_of(monitor)] == [
        retention.start_of_hour(kept.checked_at)
    ]


def test_deleting_old_hours_reads_none_of_them(monitor):
    for hour in range(3):
        add_check(monitor, NOW - timedelta(days=92, hours=hour))
    retention.roll_up(NOW)

    with CaptureQueriesContext(connection) as queries:
        assert retention.forget(NOW) == 3

    (delete,) = [query["sql"] for query in queries]
    assert delete.startswith('DELETE FROM "check_hours"'), delete


A_WEEK_OF_CHECKS = """
INSERT INTO checks (monitor_id, checked_at, outcome, status_code, latency_ms)
SELECT id, %(now)s::timestamptz - n * interval '5 minutes', 'up', 200, 100
FROM generate_series(1, 7 * 24 * 12 + 12) AS n CROSS JOIN monitors
"""
NINETY_DAYS_OF_HOURS = """
INSERT INTO check_hours (monitor_id, hour, checks, failures, latency_buckets,
                         judged_ms, down_ms, degraded_ms, maintenance_ms)
SELECT id, date_trunc('hour', %(now)s::timestamptz, 'UTC') - n * interval '1 hour',
       12, 0, '{}', 3600000, 0, 0, 0
FROM generate_series(2, 90 * 24) AS n CROSS JOIN monitors
"""
READ_IN_FULL = """
SELECT relname, seq_tup_read FROM pg_stat_xact_user_tables
WHERE schemaname = current_schema() AND relname IN ('checks', 'check_hours')
ORDER BY relname
"""


def test_the_hourly_job_reads_neither_large_table_in_full():
    """Each hour it writes one hour's rows and deletes another's, whatever is kept."""
    now = timezone.now()
    for n in range(10):
        create_monitor(name=f"service-{n}")
    with connection.cursor() as cursor:
        cursor.execute(A_WEEK_OF_CHECKS, {"now": now})
        cursor.execute(NINETY_DAYS_OF_HOURS, {"now": now})
        cursor.execute("ANALYZE checks, check_hours, monitors")
        cursor.execute(READ_IN_FULL)
        before = cursor.fetchall()

        done = rollup.hourly()

        cursor.execute(READ_IN_FULL)
        assert cursor.fetchall() == before
    assert done is not None
    hours, _, checks_deleted, _, _ = done
    assert hours >= 10
    assert checks_deleted > 0


def test_hours_are_kept_longer_than_the_longest_window_read():
    windows = [*UPTIME_WINDOWS_DAYS, status_page.WINDOW_DAYS]

    assert retention.HOURS_KEPT > timedelta(days=max(windows))


# --- uptime over what is left -------------------------------------------------------


def month(monitor: Monitor, now: datetime = NOW) -> uptime.Totals | None:
    return uptime.totals(Q(monitor=monitor), 30, now).get(monitor.pk)


def test_a_long_window_adds_up_the_same_after_the_raw_checks_are_gone(monitor):
    add_check(monitor, NOW - timedelta(days=20), outcome="down")
    add_check(monitor, NOW - timedelta(days=20, minutes=1))
    add_check(monitor, NOW - timedelta(days=9))
    add_check(monitor, NOW - timedelta(days=2), outcome="down")
    add_check(monitor, NOW - timedelta(minutes=10))  # its hour is still running
    before = month(monitor)

    retention.roll_up(NOW)
    assert retention.prune(NOW) == 3

    after = month(monitor)
    assert before is not None and after is not None
    assert (before.checks, before.failures) == (5, 2)
    assert (after.checks, after.failures) == (5, 2)


def test_a_check_is_counted_once_whether_summed_up_or_not(monitor):
    """Summed up but not deleted yet: in check_hours and still in checks."""
    add_check(monitor, ELEVEN)
    add_check(monitor, NOW - timedelta(minutes=10))
    retention.roll_up(NOW)

    after = month(monitor)

    assert after is not None
    assert after.checks == 2


def test_checks_older_than_the_window_are_left_out_of_the_sums(monitor):
    add_check(monitor, NOW - timedelta(days=31), outcome="down")
    add_check(monitor, NOW - timedelta(days=29))
    retention.roll_up(NOW)

    after = month(monitor)

    assert after is not None
    assert (after.checks, after.failures) == (1, 0)


def test_a_long_window_starts_at_the_top_of_its_first_hour(monitor):
    """Thirty days before 12:30 is 12:30. Its hour is one row from 12:00, so the
    check at 12:10 counts although it is twenty minutes too old."""
    add_check(monitor, NOW - timedelta(days=30, minutes=20))
    add_check(monitor, NOW - timedelta(days=30, minutes=31), outcome="down")  # 11:59
    assert month(monitor) is None

    retention.roll_up(NOW)

    after = month(monitor)
    assert after is not None
    assert (after.checks, after.failures) == (1, 0)


def test_monitors_are_kept_apart(monitor):
    other = create_monitor(name="other")
    add_check(monitor, ELEVEN)
    add_check(other, ELEVEN, outcome="down")
    add_check(other, NOW - timedelta(minutes=1), outcome="down")
    retention.roll_up(NOW)

    both = uptime.totals(Q(monitor__in=[monitor, other]), 30, NOW)

    assert (both[monitor.pk].checks, both[monitor.pk].failures) == (1, 0)
    assert (both[other.pk].checks, both[other.pk].failures) == (2, 2)


def test_a_window_the_raw_checks_cover_is_exact_and_a_longer_one_is_within_5_percent(
    monitor,
):
    for minute in range(19):
        add_check(monitor, ELEVEN + timedelta(minutes=minute), latency_ms=100)
    add_check(monitor, ELEVEN + timedelta(minutes=30), latency_ms=300)
    retention.roll_up(NOW)

    week = uptime.totals(Q(monitor=monitor), 7, NOW)[monitor.pk]
    longer = uptime.totals(Q(monitor=monitor), 30, NOW)[monitor.pk]

    assert week.p95_latency_ms == 100  # the 19th of 20, from the rows themselves
    assert longer.p95_latency_ms == latency.value_of(int(B100))  # the 19th of 20
    assert longer.p95_latency_ms == pytest.approx(100, rel=0.05)


def test_one_timeout_in_an_hour_does_not_move_the_p95_of_a_month(monitor):
    """Why hours keep bucket counts and not their own p95. The first hour's p95 is
    about 345 ms (the timeout, among 20 checks) and the second's 100 ms. Their
    average would say 220 ms, but of the 40 checks all but one took 100 ms."""
    for minute in range(19):
        add_check(monitor, ELEVEN - timedelta(minutes=minute + 1), latency_ms=100)
    add_check(monitor, ELEVEN - timedelta(minutes=30), outcome="down", latency_ms=5000)
    for minute in range(20):
        add_check(monitor, ELEVEN + timedelta(minutes=minute), latency_ms=100)
    retention.roll_up(NOW)

    after = month(monitor)

    assert after is not None
    assert after.p95_latency_ms == pytest.approx(100, rel=0.05)


def test_latencies_of_checks_not_summed_up_yet_are_counted_in(monitor):
    for minute in range(3):
        add_check(monitor, ELEVEN + timedelta(minutes=minute), latency_ms=100)
    add_check(monitor, NOW - timedelta(minutes=5), latency_ms=500)  # still raw
    retention.roll_up(NOW)

    after = month(monitor)

    assert after is not None
    assert after.p95_latency_ms == pytest.approx(500, rel=0.05)  # the 4th of 4


def test_a_window_no_longer_than_the_keep_never_reads_the_sums(monitor, settings):
    settings.PULSE_RAW_CHECK_DAYS = 30
    add_check(monitor, ELEVEN - timedelta(hours=1), latency_ms=100)
    add_check(monitor, ELEVEN, latency_ms=300)
    retention.roll_up(NOW)

    after = month(monitor)

    assert after is not None
    assert after.p95_latency_ms == 300  # exact: the 2nd of 2


ages = st.integers(min_value=0, max_value=29 * 24 * 60)  # minutes: inside 30 days
outcomes = st.sampled_from(["up", "degraded", "down"])


@hypothesis_settings(max_examples=40, deadline=None)
@given(checks=st.lists(st.tuples(ages, outcomes, st.booleans()), max_size=25))
def test_counts_over_a_month_do_not_change_when_checks_are_rolled_up_and_deleted(
    checks,
):
    """Whatever the checks, their outcomes and marks, and wherever they fall:
    rolling up and deleting moves them from one table to the other and loses or
    doubles none."""
    Monitor.objects.all().delete()  # one database transaction holds every example
    monitor = create_monitor()
    for minutes, outcome, marked in checks:
        add_check(
            monitor,
            NOW - timedelta(minutes=minutes),
            outcome=outcome,
            during_maintenance=marked,
        )
    before = month(monitor)

    retention.roll_up(NOW)
    retention.prune(NOW)

    after = month(monitor)
    if before is None:
        assert after is None
    else:
        assert after is not None
        assert counts_of(after) == counts_of(before)


def counts_of(totals: uptime.Totals) -> tuple[int, int, int, int]:
    return (
        totals.checks,
        totals.failures,
        totals.maintenance_checks,
        totals.maintenance_failures,
    )


codes = st.sampled_from([None, 200, 301, 503, 999])
causes = st.sampled_from([None, "timeout", "wrong_status"])


@hypothesis_settings(max_examples=40, deadline=None)
@given(
    checks=st.lists(
        st.tuples(st.integers(0, 12 * 24 * 60), outcomes, codes, causes), max_size=25
    ),
    hours_since_last_roll_up=st.integers(0, 10 * 24),
)
# The roll-up stopped ten days ago, between a check summed up and one that is not.
@example(
    checks=[
        (11 * 24 * 60, "up", 200, None),
        (9 * 24 * 60, "down", 503, "wrong_status"),
    ],
    hours_since_last_roll_up=10 * 24,
)
def test_no_code_or_cause_is_lost_or_doubled_by_rolling_up_and_deleting(
    checks, hours_since_last_roll_up
):
    """Whatever the checks, and however long the roll-up has not run: every code,
    cause and correct answer is counted once, in an hourly row or in a raw check
    whose hour is not summed up, before deleting and after."""
    Monitor.objects.all().delete()  # one database transaction holds every example
    monitor = create_monitor()
    for minutes, outcome, code, cause in checks:
        add_answer(
            monitor,
            NOW - timedelta(minutes=minutes),
            code=code,
            cause=cause,
            outcome=outcome,
        )
    before = counted()

    retention.roll_up(NOW - timedelta(hours=hours_since_last_roll_up))
    retention.prune(NOW)

    assert counted() == before


def counted() -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    columns = ("status_counts", "error_counts", "passing_latency_buckets")
    for row in CheckHour.objects.values_list(*columns):
        for column, values in zip(columns, row, strict=True):
            counts.update({(column, key): n for key, n in values.items()})
    summed_until = retention.rolled_up_until()
    raw = Check.objects.all()
    if summed_until is not None:
        raw = raw.filter(checked_at__gte=summed_until)
    for code, cause, outcome in raw.values_list("status_code", "error_type", "outcome"):
        if code is not None:
            counts["status_counts", str(code)] += 1
        if cause is not None:
            counts["error_counts", cause] += 1
        if outcome != "down":
            counts["passing_latency_buckets", B100] += 1
    return counts


# --- through the API and the task ---------------------------------------------------


@pytest.mark.starts_in_public
def test_the_task_sums_up_then_deletes(acme):
    now = timezone.now()
    with acme:
        monitor = create_monitor()
        add_check(monitor, now - timedelta(days=8))
        add_check(monitor, now - timedelta(days=1))

        add_check(monitor, now - timedelta(days=100))

    tasks.roll_up_checks()

    with acme:
        assert CheckHour.objects.count() == 2  # the hour from 100 days ago is gone
        assert Check.objects.count() == 1


@pytest.mark.starts_in_public
def test_the_task_leaves_a_deleted_organization_as_it_is(acme, globex):
    """Restored, it is summed up from where it stopped (docs/adr/0061)."""
    long_ago = timezone.now() - timedelta(days=100)
    for org in (acme, globex):
        with org:
            add_check(create_monitor(None), long_ago)
            another_checked_lately()
    mark_deleted(acme)

    tasks.roll_up_checks()

    with acme:
        assert Check.objects.filter(checked_at=long_ago).exists()
    with globex:
        assert not Check.objects.filter(checked_at=long_ago).exists()


def test_uptime_over_30_days_outlives_the_raw_checks(api, monitor):
    now = timezone.now()
    add_check(monitor, now - timedelta(days=20), outcome="down", latency_ms=400)
    add_check(monitor, now - timedelta(days=10), latency_ms=200)
    another_checked_lately()
    tasks.roll_up_checks()
    assert not monitor.checks.exists()

    body = api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": 30}).json()

    assert body["p95_latency_ms"] == pytest.approx(400, rel=0.05)  # the 2nd of 2
    assert body | {"p95_latency_ms": None} == {
        "days": 30,
        "uptime_percent": 50.0,
        "maintenance_percent": 0.0,
        "p95_latency_ms": None,
        "checks": 2,
        # created just now, its checks dated before: no hour of it counts yet
        "coverage_percent": None,
        "hours_without_checks": 0,
    }


def test_the_status_page_outlives_the_raw_checks(anon):
    monitor = create_monitor(is_public=True)
    add_check(monitor, timezone.now() - timedelta(days=60), outcome="down")
    add_check(monitor, timezone.now() - timedelta(days=30))
    another_checked_lately()
    tasks.roll_up_checks()
    assert not monitor.checks.exists()

    (entry,) = anon.get("/status").json()["monitors"]

    assert entry["uptime_percent"] == 50.0


def test_uptime_over_30_days_takes_eight_queries_however_many_hours(
    api, monitor, django_assert_num_queries
):
    now = timezone.now()
    for day in range(1, 25):
        add_check(monitor, now - timedelta(days=day))
    tasks.roll_up_checks()

    # SET search_path into the organization, the token's user with their
    # membership, the monitor, how far the roll-up got, the hours' counts, the
    # hours' latency buckets, the checks since, coverage
    with django_assert_num_queries(8):
        api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": 30})


@pytest.mark.parametrize("monitors", [1, 8])
def test_the_status_page_takes_eight_queries_once_hours_are_summed_up(
    django_assert_num_queries, monitors
):
    for n in range(monitors):
        add_check(
            create_monitor(name=f"m{n}", is_public=True),
            timezone.now() - timedelta(days=3),
        )
    tasks.roll_up_checks()

    # Plus one: the roll-up visited every organization, so the SET search_path
    # that comes back to this one is sent with the page's first query.
    with django_assert_num_queries(8 + 1):
        page = status_page.build_status_page()

    assert len(page["monitors"]) == monitors
