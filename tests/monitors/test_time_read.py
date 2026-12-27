"""The one statement the uptime endpoint, the breakdown, the status page and the report
read time with (docs/adr/0065, part 2): random histories against a second, plain-Python
reading of the rule, whatever is summed up already and whichever of them asks."""

import random
from collections import defaultdict
from datetime import date

import pytest
from django.db.models import Q
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import (
    daily,
    estimates,
    folding,
    reliability,
    retention,
    status_figures,
    uptime,
)
from monitors.models import CheckDay, Monitor, MonitorTeamPeriod
from monitors.report_sums import Sums
from monitors.uptime import NO_TIME, Time
from tests.monitors.test_timeline import (
    HOUR_MS,
    Period,
    Seen,
    a_history,
    expected,
    grace,
    moment,
    with_history,
)

pytestmark = pytest.mark.django_db

DAY_MS = 24 * HOUR_MS
STORED_FROM = daily.DAY + retention.SETTLE
Moves = list[tuple[int, int]]


def due_before(since: int, interval_s: int, at_ms: int) -> int:
    """The checks due from `since` on, one every interval, before `at_ms`."""
    return -(-(at_ms - since) // (interval_s * 1000))


def by_hour(now: int, periods: list[Period], checks: list[Seen]) -> dict[int, Time]:
    """Every hour the monitor was alive in, period by period."""
    found: defaultdict[int, Time] = defaultdict(Time)
    counts_from = 0
    for n, (interval, since, until) in enumerate(periods):
        if n == 0 or periods[n - 1][2] != since:
            counts_from = since + grace(interval)
        ends = now if until is None else until
        start = since
        while start < ends:
            hour = start // HOUR_MS
            cut = min(ends, (hour + 1) * HOUR_MS)
            found[hour] += Time(
                eligible_ms=max(0, cut - max(start, counts_from)),
                checks_due=due_before(since, interval, cut)
                - due_before(since, interval, start),
            )
            start = cut
    for hour_at, times in expected(now, periods, checks).items():
        judged, down, slow, maintenance = times
        found[round((hour_at - moment(0)).total_seconds() * 1000) // HOUR_MS] += Time(
            -maintenance, maintenance, judged, slow, down, 0
        )
    return found


def until_then(
    now: int, periods: list[Period], checks: list[Seen]
) -> tuple[list[Period], list[Seen]]:
    """The same history as it was at `now`."""
    return (
        [
            (interval, since, None if until is None or until >= now else until)
            for interval, since, until in periods
            if since < now
        ],
        [check for check in checks if check[0] < now],
    )


def moves(monitor: Monitor, r: random.Random, now: int) -> Moves:
    """The monitor's teams: 0 for none, then up to four moves."""
    at = [0, *sorted(r.randint(0, now) for _ in range(r.randint(0, 4)))]
    teams: Moves = [(start, r.choice([0, 7, 8])) for start in at]
    MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).delete()
    MonitorTeamPeriod.objects.bulk_create(
        MonitorTeamPeriod(
            monitor_id=monitor.pk,
            team_id=team or None,
            since=moment(start),
            until=moment(teams[n + 1][0]) if n + 1 < len(teams) else None,
        )
        for n, (start, team) in enumerate(teams)
    )
    return teams


def day_of(hour: int) -> date:
    return moment(hour * HOUR_MS).date()


@hypothesis_settings(deadline=None, max_examples=80)
@given(seed=st.integers(0, 2**32), kept_days=st.sampled_from([1, 7]))
def test_any_history_reads_the_same_from_checks_hours_and_days(seed, kept_days):
    r = random.Random(seed)
    now, periods, checks = a_history(r)
    now -= r.choice([0, r.randint(0, HOUR_MS - 1)])
    periods, checks = until_then(now, periods, checks)
    if not periods:
        return
    hours = by_hour(now, periods, checks)
    CheckDay.objects.all().delete()  # one database transaction holds every example
    monitor = with_history(periods, checks)
    teams = moves(monitor, r, now)
    of, at = Q(pk=monitor.pk), moment(now)
    window = r.choice([1, 2, 7])

    in_window: defaultdict[date, Time] = defaultdict(Time)
    in_team: defaultdict[tuple[date, int], Time] = defaultdict(Time)
    for hour, time in hours.items():
        if hour >= (now - window * DAY_MS) // HOUR_MS:
            in_window[day_of(hour)] += time
        team = [name for start, name in teams if start <= hour * HOUR_MS][-1]
        in_team[(day_of(hour), team)] += time
    first, last = min(map(day_of, hours)), at.date()

    def check() -> None:
        assert uptime.time_per_day(of, window, at).get(monitor.pk, {}) == in_window
        in_all = sum(in_window.values(), NO_TIME)
        assert uptime.time_in_all(of, window, at).get(monitor.pk, NO_TIME) == in_all
        shown = status_figures.figures(of, window, at)
        assert shown.get(monitor.pk, status_figures.NOTHING).time == in_all
        assert {
            (day.day, day.team_id or 0): day.time
            for day in daily.figures(first, last, at)
            if day.monitor_id == monitor.pk
        } == in_team

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("django.conf.settings.PULSE_RAW_CHECK_DAYS", kept_days)
        check()
        for part in sorted(r.random() for _ in range(3)):
            run_at = moment(int(now * part))
            retention.roll_up(run_at)
            retention.prune(run_at)
            check()
            folding.fold()
            check()
        retention.roll_up(at)
        estimates.fill()
        folding.fold()
        daily.roll_up_days(at)
        check()
    stored_days = CheckDay.objects.filter(monitor_id=monitor.pk)
    assert {row.day for row in stored_days} == {
        day for day, _ in in_team if moment(now) >= daily.start_of(day) + STORED_FROM
    }
    for stored in stored_days:
        assert not stored.time_estimated
        assert in_team[(stored.day, stored.team_id or 0)] == Time(
            **{name: getattr(stored, name) for name in uptime.TIME_FIELDS}
        )
    week = reliability.period(7, None, at)
    sums = Sums(week.first, week.last, week.start, week.end, None, at)
    _, listed = sums.monitors(limit=40, offset=0)
    found = [row for row in listed if row["id"] == monitor.pk]
    in_all = sum(hours.values(), NO_TIME)
    assert [Time(**{n: row[n] for n in uptime.TIME_FIELDS}) for row in found] == (
        [in_all] if found else []
    )
    assert found or in_all == NO_TIME
