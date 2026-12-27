"""How much of an incident no check stands for (docs/adr/0065): `unobserved_minutes`
of its detail. The same rule as the reports', cut at the incident's own two ends."""

import random
from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import estimates, folding, retention, unobserved
from monitors.models import (
    CheckHour,
    Incident,
    Monitor,
    MonitorIntervalPeriod,
)
from monitors.unobserved import unobserved_ms
from tests.conftest import create_monitor
from tests.monitors.test_daily_figures import (
    alive_from,
    counted_again,
    interval_changed_at,
)
from tests.monitors.test_hour_estimates import old_hour
from tests.monitors.test_timeline import (
    HOUR_MS,
    a_history,
    alive,
    at,
    every,
    expected,
    moment,
    one,
    roll_up,
    slots,
    with_history,
)

pytestmark = pytest.mark.django_db

DAY = "2026-11-10T"
MINUTE_MS = 60_000
SOON = at(f"{DAY}12:00")


def incident(monitor: Monitor, start: str, end: str | None) -> Incident:
    return Incident.objects.create(
        monitor=monitor,
        opened_at=at(f"{DAY}{start}"),
        resolved_at=None if end is None else at(f"{DAY}{end}"),
    )


def minutes(found: Incident, now: datetime = SOON) -> float | None:
    ms = unobserved_ms(found, now)
    return None if ms is None else ms / MINUTE_MS


def test_checks_on_time_leave_nothing_unobserved():
    monitor = alive(60)
    every(monitor, 60, f"{DAY}10:00", f"{DAY}10:30", "down")

    assert minutes(incident(monitor, "10:02:03", "10:20:11")) == 0


def test_twenty_lost_checks_in_an_outage_of_two_minutes():
    """The checks of 10:05 to 10:24 were lost. The one of 10:04 stands until 10:05:10."""
    monitor = alive(60)
    every(monitor, 60, f"{DAY}10:00", f"{DAY}10:05", "down")
    every(monitor, 60, f"{DAY}10:25", f"{DAY}10:40")

    found = minutes(incident(monitor, "10:03", "10:26"))

    assert found == pytest.approx(19 + 50 / 60)


def test_an_open_incident_is_counted_until_now():
    monitor = alive(60)
    every(monitor, 60, f"{DAY}10:00", f"{DAY}10:05", "down")

    found = minutes(incident(monitor, "10:03", None), at(f"{DAY}10:15:10"))

    assert found == 10


def test_maintenance_was_looked_at_and_an_invalid_check_was_not():
    monitor = alive(60)
    every(monitor, 60, f"{DAY}10:00", f"{DAY}10:10", "down", maintenance=True)
    every(monitor, 60, f"{DAY}10:10", f"{DAY}10:15", "invalid")
    every(monitor, 60, f"{DAY}10:15", f"{DAY}10:20")

    assert minutes(incident(monitor, "10:05", "10:18")) == 5


def test_the_hours_in_between_come_from_their_sums():
    """Twenty lost checks at 10:30, in an hour whose checks are gone from the reading."""
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}10:30", "down")
    every(monitor, 60, f"{DAY}10:50", f"{DAY}12:00", "down")
    long = incident(monitor, "08:30", "11:40")
    raw = minutes(long)
    roll_up(f"{DAY}12:00")

    assert raw == minutes(long) == pytest.approx(19 + 50 / 60)


def test_a_week_long_incident_reads_few_checks():
    monitor = alive(60)
    every(monitor, 60, "2026-11-03T00:00", "2026-11-10T00:00", "down")
    roll_up("2026-11-10T00:00")
    week = Incident.objects.create(
        monitor=monitor,
        opened_at=at("2026-11-03T00:30"),
        resolved_at=at("2026-11-09T23:30"),
    )
    with CaptureQueriesContext(connection) as captured:
        assert unobserved_ms(week, SOON) == 0

    read = 0
    with connection.cursor() as cursor:
        for query in captured.captured_queries:
            cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query['sql']}")
            ((plan,),) = cursor.fetchall()
            read += checks_read(plan[0]["Plan"])
    assert read < 400, "its first and its last hour's, not its 10,000"


def checks_read(node) -> int:
    own = node["Actual Rows"] * node["Actual Loops"]
    here = own if node.get("Relation Name") == "checks" else 0
    return int(here + sum(map(checks_read, node.get("Plans", []))))


def test_it_is_not_known_once_the_checks_around_its_opening_are_gone(settings):
    settings.PULSE_RAW_CHECK_DAYS = 1
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}12:00", "down")
    old = incident(monitor, "09:30", "11:40")
    roll_up(f"{DAY}12:00")
    assert minutes(old) == 0

    later = SOON + timedelta(days=5)
    every(monitor, 60, "2026-11-15T10:00", "2026-11-15T12:00")
    roll_up("2026-11-15T12:00")
    retention.prune(later)

    assert minutes(old, later) is None


def test_checks_an_open_incident_keeps_do_not_pass_for_the_missing_ones(settings):
    """A latency incident keeps the last answers before an outage; the failed checks
    that opened the outage's own incident are gone."""
    settings.PULSE_RAW_CHECK_DAYS = 1
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}09:00", "degraded")
    Incident.objects.create(
        monitor=monitor, kind=Incident.Kind.LATENCY, opened_at=at(f"{DAY}08:03")
    )
    every(monitor, 60, f"{DAY}09:00", f"{DAY}12:00", "down")
    outage = incident(monitor, "09:02:30", None)
    later = SOON + timedelta(days=5)
    every(monitor, 60, "2026-11-15T10:00", "2026-11-15T12:00", "down")
    roll_up("2026-11-15T12:00")

    retention.prune(later)

    assert monitor.checks.filter(checked_at__lt=at(f"{DAY}09:00")).exists()
    assert minutes(outage, later) is None


def test_an_incident_opened_by_hand_on_a_monitor_never_checked_is_all_unobserved():
    assert minutes(incident(alive(60), "10:00", "11:00")) == 60


def test_it_is_not_known_with_hours_that_kept_no_time_or_only_an_estimate():
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}12:00", "down")
    long = incident(monitor, "08:30", "11:40")
    roll_up(f"{DAY}12:00")
    tenth = CheckHour.objects.filter(monitor=monitor, hour=at(f"{DAY}10:00"))

    tenth.update(time_estimated=True)
    estimated = minutes(long)
    tenth.update(
        time_estimated=False,
        judged_ms=None,
        down_ms=None,
        degraded_ms=None,
        maintenance_ms=None,
    )

    assert (estimated, minutes(long)) == (None, None)


def test_it_is_not_known_once_the_hours_in_between_are_forgotten(settings):
    settings.PULSE_RAW_CHECK_DAYS = 365
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}12:00", "down")
    long = incident(monitor, "08:30", "11:40")
    roll_up(f"{DAY}12:00")
    later = SOON + retention.HOURS_KEPT + timedelta(days=1)
    retention.forget(later)

    assert minutes(long, later) is None


def test_intervals_changed_many_times_in_its_first_hour_make_it_unknown():
    """The hour's periods were folded into one row: which check had which is gone."""
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}12:00", "down")
    for minute, interval_s in ((5, 120), (10, 60), (15, 120), (20, 60)):
        interval_changed_at(monitor, interval_s, at(f"{DAY}09:{minute:02}"))
    long = incident(monitor, "09:30", "11:40")
    roll_up(f"{DAY}12:00")
    before = minutes(long)

    assert folding.fold() > 0
    assert (before, minutes(long)) == (0, None)


def test_a_check_of_a_daily_monitor_stands_for_the_incident_the_next_day():
    monitor = alive(86_400)
    one(monitor, "2026-11-09T10:00", "down")

    assert minutes(incident(monitor, "08:00", "10:10:10")) == 10


@hypothesis_settings(deadline=None, max_examples=60)
@given(seed=st.integers(0, 2**32), kept_days=st.sampled_from([1, 7]))
def test_any_history_reads_the_same_cut_anywhere_and_after_every_hourly_job(
    seed, kept_days
):
    """From whole hours it is what a second reading of the rule says; cut at any moment
    its two parts add up; and once the hours are summed up, pruned and folded, it is
    the same or not known."""
    r = random.Random(seed)
    now, periods, checks = a_history(r)
    monitor = with_history(periods, checks)
    observed = {
        hour: judged + maintenance
        for hour, (judged, _, _, maintenance) in expected(now, periods, checks).items()
    }

    def between(start: int, end: int) -> int | None:
        cut = Incident(
            monitor=monitor, opened_at=moment(start), resolved_at=moment(end)
        )
        return unobserved_ms(cut, moment(now))

    made = periods[0][1]
    first, last = sorted(
        r.randint(-(-made // HOUR_MS), now // HOUR_MS) for _ in range(2)
    )
    start, middle, end = sorted(r.randint(made, now) for _ in range(3))
    stretches = [(first * HOUR_MS, last * HOUR_MS), (start, end)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(unobserved, "RAW_AT_MOST", timedelta(days=6))
        whole, whole_cut = (between(*stretch) for stretch in stretches)
        parts = (between(start, middle), between(middle, end))

    assert whole == (last - first) * HOUR_MS - sum(
        ms
        for hour, ms in observed.items()
        if moment(first * HOUR_MS) <= hour < moment(last * HOUR_MS)
    )
    assert None not in parts and whole_cut == sum(filter(None, parts))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.conf.settings.PULSE_RAW_CHECK_DAYS", kept_days)
        run_at = moment(now) + retention.SETTLE
        for step in (retention.roll_up, retention.prune, lambda _: folding.fold()):
            step(run_at)
            for stretch, before in zip(stretches, (whole, whole_cut), strict=True):
                assert between(*stretch) in (before, None)


def test_the_last_hour_needs_the_check_that_stands_for_its_start():
    """A check every two hours: the last one before the end was made two hours before,
    and the prune took it."""
    monitor = alive(7_200)
    every(monitor, 7_200, f"{DAY}00:30", f"{DAY}12:00", "down")
    long = incident(monitor, "02:40", "10:10")
    roll_up(f"{DAY}12:00")
    assert minutes(long) == 0

    monitor.checks.filter(checked_at=at(f"{DAY}08:30")).delete()

    assert minutes(long) is None


# --- after an upgrade from v0.2.0, which kept no intervals and no times --------------


def upgraded(monitor: Monitor, moment: str) -> None:
    """The interval history begins now, as the migration leaves it."""
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(since=at(moment))
    counted_again()


@pytest.mark.parametrize("made_every, interval_s", [(300, 60), (60, 300)])
def test_it_is_not_known_from_before_the_interval_was_recorded(made_every, interval_s):
    """The interval was changed under v0.2.0: today's is not the one of these checks."""
    monitor = alive(interval_s)
    every(monitor, made_every, f"{DAY}10:00", f"{DAY}12:00", "down")
    upgraded(monitor, f"{DAY}11:00")

    assert minutes(incident(monitor, "10:05", "10:45")) is None
    assert minutes(incident(monitor, "10:05", "11:45")) is None


def test_it_is_not_known_when_only_the_check_before_its_opening_is_that_old():
    monitor = alive(3_600)
    one(monitor, f"{DAY}10:30", "down")
    upgraded(monitor, f"{DAY}10:45")

    assert minutes(incident(monitor, "11:00", "11:20")) is None


def test_it_is_known_again_for_incidents_since_the_upgrade():
    monitor = alive(60)
    every(monitor, 60, f"{DAY}08:00", f"{DAY}12:00", "down")
    upgraded(monitor, f"{DAY}10:00")

    assert minutes(incident(monitor, "10:01", "11:40")) == 0


def test_hours_a_slow_monitors_check_covers_are_not_unobserved_before_their_estimate():
    """After a rollback v0.2.0 summed up hours: it writes no row for an hour without a
    check, so nothing of the daily monitor says that its hours wait."""
    daily = alive_from(
        create_monitor(name="daily", interval_s=86_400), at("2026-10-01")
    )
    one(daily, f"{DAY}09:30", "down")
    minutely = alive_from(create_monitor(name="minutely"), at("2026-10-01"))
    every(minutely, 60, f"{DAY}09:00", f"{DAY}15:00")
    long = incident(daily, "09:31", None)
    now = at(f"{DAY}15:20")
    roll_up(f"{DAY}10:00")
    assert minutes(long, now) == 0

    for hour in range(10, 15):
        old_hour(minutely, f"{DAY}{hour}:00", 60)

    assert minutes(long, now) is None
    roll_up(f"{DAY}15:00")
    assert minutes(long, now) == 0


def test_a_day_at_most_is_read_from_raw_checks():
    """The hourly job has not run since the day before."""
    monitor = alive(3_600)
    every(monitor, 3_600, f"{DAY}00:00", "2026-11-12T00:00", "down")
    roll_up(f"{DAY}02:00")
    long = incident(monitor, "00:30", None)

    assert minutes(long, at("2026-11-11T02:00")) == 0
    assert minutes(long, at("2026-11-11T02:01")) is None


@hypothesis_settings(deadline=None, max_examples=30)
@given(seed=st.integers(0, 2**32), kept_days=st.sampled_from([1, 7]))
def test_after_an_upgrade_and_a_rollback_it_is_right_or_not_known(seed, kept_days):
    """The truth has every period; the table only those since the upgrade. The hours
    summed up by v0.2.0 have no time, or no row at all."""
    r = random.Random(seed)
    now, periods, checks = a_history(r)
    index = r.randrange(len(periods))
    interval_s, since, until = periods[index]
    upgrade = r.randint(since, now if until is None else until)
    # Not within the grace of the period's start, which v0.2.0 did not record either.
    upgrade = max(upgrade, since + 10_000)
    if upgrade >= (now if until is None else until):
        return
    truth = list(slots(now, periods, checks))
    monitor = with_history(periods, checks)
    MonitorIntervalPeriod.objects.filter(since__lt=moment(since)).delete()
    MonitorIntervalPeriod.objects.filter(since=moment(since)).update(
        since=moment(upgrade)
    )
    neighbour = alive_from(create_monitor(name="n", interval_s=3_600), moment(0))
    MonitorIntervalPeriod.objects.filter(monitor_id=neighbour.pk).update(
        since=moment(upgrade)
    )
    every_hour = [(hour * HOUR_MS + 300_000, "up", False) for hour in range(120)]
    every_hour = [seen for seen in every_hour if seen[0] < now]
    neighbour.checks.bulk_create(
        neighbour.checks.model(
            monitor=neighbour,
            checked_at=moment(began),
            outcome=outcome,
            latency_ms=100,
            during_maintenance=False,
        )
        for began, outcome, _ in every_hour
    )
    counted_again()

    def summed_up_by_v020(start: int, stop: int) -> None:
        for of, seen in ((monitor, checks), (neighbour, every_hour)):
            for hour in {began // HOUR_MS for began, *_ in seen}:
                if start <= hour < stop:
                    here = [o for began, o, _ in seen if began // HOUR_MS == hour]
                    invalid = here.count("invalid")
                    old_hour(
                        of,
                        moment(hour * HOUR_MS).isoformat()[:19],
                        len(here) - invalid,
                        invalid_checks=invalid,
                    )

    stretches = [
        tuple(sorted(r.randint(low, now) for _ in range(2)))
        for low in (0, 0, upgrade, upgrade)
    ]

    def right_or_not_known(step: str) -> None:
        for start, end in stretches:
            seen_ms = sum(
                max(0, min(stop, end) - max(began, start))
                for began, stop, outcome, in_maintenance in truth
                if in_maintenance or outcome != "invalid"
            )
            cut = Incident(
                monitor=monitor, opened_at=moment(start), resolved_at=moment(end)
            )
            found = unobserved_ms(cut, moment(now))
            assert found in (end - start - seen_ms, None), (step, start, end, upgrade)

    first = upgrade // HOUR_MS
    back = r.randint(first, now // HOUR_MS)
    again = r.randint(back, now // HOUR_MS)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.conf.settings.PULSE_RAW_CHECK_DAYS", kept_days)
        summed_up_by_v020(0, first)
        right_or_not_known("upgraded")
        if back > first:
            retention.roll_up(moment(back * HOUR_MS) + retention.SETTLE)
            right_or_not_known("summed up")
        summed_up_by_v020(back, again)
        right_or_not_known("after a rollback")
        run_at = moment(now) + retention.SETTLE
        for name, job in (
            ("roll_up", lambda: retention.roll_up(run_at)),
            ("fill", estimates.fill),
            ("prune", lambda: retention.prune(run_at)),
            ("fold", folding.fold),
        ):
            job()
            right_or_not_known(name)
