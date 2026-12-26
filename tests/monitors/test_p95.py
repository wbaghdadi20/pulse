"""One definition of the p95, the nearest rank: the same checks give the same figure
from their rows and, within 5%, from the hours they were summed up into."""

import math
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone
from hypothesis import example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from rest_framework.test import APIClient

from monitors import tasks
from monitors.models import Check, CheckHour, Monitor
from tests.conftest import (
    another_checked_lately,
    client_for,
    create_monitor,
    default_owner,
)
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db

WEEK, MONTH, QUARTER = 7, 30, 90
ONE_TIMEOUT_IN_20 = [100] * 19 + [30_000]


@pytest.fixture(autouse=True)
def now(monkeypatch, settings) -> datetime:
    """The clock stands still, so that every request reads the same window."""
    settings.PULSE_RAW_CHECK_DAYS = WEEK
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 1_000_000
    moment = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: moment)
    return moment


def add_checks(monitor: Monitor, checks: Iterable[tuple[datetime, str, int]]) -> None:
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=at,
            outcome=outcome,
            status_code=500 if outcome == "down" else 200,
            latency_ms=latency_ms,
            error_type="wrong_status" if outcome == "down" else None,
        )
        for at, outcome, latency_ms in checks
    )


def nearest_rank(latencies: list[int]) -> int | None:
    """The smallest latency that at least 95% of them do not exceed."""
    if not latencies:
        return None
    return sorted(latencies)[math.ceil(len(latencies) * 95 / 100) - 1]


def is_within_5_percent(shown: int | None, real: int | None) -> bool:
    if shown is None or real is None:
        return shown is real
    # A bucket counts 0 ms as 1, and an answer is rounded to a whole millisecond.
    shown, real = max(shown, 1), max(real, 1)
    return abs(shown - real) <= 0.05 * real + 0.5


def get(client: APIClient, path: str, **query: Any) -> dict[str, Any]:
    response = client.get(path, query)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def p95s(client: APIClient, monitor: Monitor, days: int) -> dict[str, int | None]:
    """Every p95 the uptime and breakdown endpoints give, by what it is of."""
    uptime = get(client, f"/monitors/{monitor.pk}/uptime/", days=days)
    breakdown = get(client, f"/monitors/{monitor.pk}/breakdown/", days=days, per="day")
    return {
        "uptime": uptime["p95_latency_ms"],
        "all": breakdown["p95_latency_ms"]["all"],
        "passing": breakdown["p95_latency_ms"]["passing"],
        **{
            day["date"]: day["p95_latency_ms"]["passing"]
            for day in breakdown["per_day"]
            if day["checks"]
        },
    }


def real_p95s(checks: list[tuple[datetime, str, int]]) -> dict[str, int | None]:
    """The same figures, from the checks themselves."""
    every = [latency_ms for _, _, latency_ms in checks]
    passing_by_day: defaultdict[date, list[int]] = defaultdict(list)
    for at, outcome, latency_ms in checks:
        passing = passing_by_day[at.astimezone(UTC).date()]
        if outcome != "down":
            passing.append(latency_ms)
    return {
        "uptime": nearest_rank(every),
        "all": nearest_rank(every),
        "passing": nearest_rank(
            [each for day in passing_by_day.values() for each in day]
        ),
        **{str(day): nearest_rank(each) for day, each in passing_by_day.items()},
    }


HOUR = 60
DAY = 24 * HOUR
latencies = st.integers(min_value=0, max_value=75_000) | st.sampled_from([100, 30_000])
outcomes = st.sampled_from(["up", "degraded", "down"])


def checks_aged(first: int, last: int) -> st.SearchStrategy[list[tuple[int, str, int]]]:
    """(minutes ago, outcome, latency)"""
    return st.lists(
        st.tuples(st.integers(first, last), outcomes, latencies), max_size=25
    )


@hypothesis_settings(max_examples=25, deadline=None)
@given(
    # Some in the hour under way, which is not summed up yet.
    in_the_week=checks_aged(0, 7 * DAY - 1),
    # The week starts at the top of an hour, up to an hour earlier.
    before_it=checks_aged(7 * DAY + HOUR, 29 * DAY),
)
@example(
    in_the_week=[(DAY + n, "up", ms) for n, ms in enumerate(ONE_TIMEOUT_IN_20)],
    before_it=[],
)
@example(
    in_the_week=[(DAY + n, "up", 100) for n in range(10)],
    before_it=[(8 * DAY + n, "up", ms) for n, ms in enumerate([100] * 9 + [30_000])],
)
def test_the_api_gives_one_p95_whether_it_reads_checks_or_hours(in_the_week, before_it):
    CheckHour.objects.all().delete()  # one database transaction holds every example
    Monitor.objects.all().delete()
    monitor = create_monitor()
    client = client_for(default_owner())
    now = timezone.now()
    checks = [
        (now - timedelta(minutes=minutes), outcome, latency_ms)
        for minutes, outcome, latency_ms in in_the_week + before_it
    ]
    add_checks(monitor, checks)
    another_checked_lately(now)
    of_the_week = real_p95s(checks[: len(in_the_week)])
    of_the_month = real_p95s(checks)

    assert p95s(client, monitor, WEEK) == of_the_week
    assert p95s(client, monitor, MONTH) == of_the_month  # nothing summed up yet

    tasks.roll_up_checks()

    kept = timedelta(days=WEEK, hours=1)
    assert not Check.objects.filter(checked_at__lt=now - kept).exists()
    assert p95s(client, monitor, WEEK) == of_the_week
    for days in (MONTH, QUARTER):
        summed_up = p95s(client, monitor, days)
        assert summed_up.keys() == of_the_month.keys()
        for name, real in of_the_month.items():
            assert is_within_5_percent(summed_up[name], real), (days, name)


def test_one_timeout_in_20_checks_is_the_p95_of_no_endpoint(now):
    """The nearest rank is the 19th of 20. Halfway to the timeout is a latency no
    check had."""
    monitor = alive_from(create_monitor(is_public=True), now - timedelta(days=6))
    add_checks(
        monitor,
        [
            (now - timedelta(days=2, minutes=minute), "up", latency_ms)
            for minute, latency_ms in enumerate(ONE_TIMEOUT_IN_20)
        ],
    )
    client = client_for(default_owner())
    tasks.roll_up_checks()

    path = f"/monitors/{monitor.pk}/uptime/"
    (on_the_status_page,) = get(client, "/status")["monitors"]
    (in_the_report,) = get(client, "/reliability/monitors/", days=WEEK)["results"]

    assert get(client, path, days=WEEK)["p95_latency_ms"] == 100
    for figures in (
        get(client, path, days=MONTH),
        on_the_status_page,
        in_the_report,
    ):
        assert figures["p95_latency_ms"] == 102  # the middle of 100 ms's bucket
