"""Uptime leaves out the checks run during maintenance and gives their share next to
it, from raw checks and from hourly sums alike; without maintenance it is what it
always was."""

from datetime import timedelta

import pytest
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import tasks, uptime
from monitors.models import Check, Monitor
from tests.conftest import another_checked_lately, create_monitor

pytestmark = pytest.mark.django_db

DAY_OF_CHECKS = 2880  # one every 30 s


def uptime_of(api, monitor, days=7):
    return api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": days}).json()


def a_day_with_a_deploy(monitor: Monitor, *, ending: timedelta) -> None:
    """A day of checks every 30 s, ending `ending` ago: a window of 60 checks, the
    first 6 of them failing (a 3-minute deploy); every other check passes."""
    end = timezone.now() - ending
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=end - timedelta(seconds=30 * n),
            outcome="down" if 1000 <= n < 1006 else "up",
            status_code=502 if 1000 <= n < 1006 else 200,
            latency_ms=50,
            during_maintenance=1000 <= n < 1060,
        )
        for n in range(DAY_OF_CHECKS)
    )


def test_a_deploy_in_its_window_does_not_lower_uptime_and_its_share_shows(api, monitor):
    a_day_with_a_deploy(monitor, ending=timedelta(hours=1))

    body = uptime_of(api, monitor)

    assert (body["uptime_percent"], body["maintenance_percent"]) == (100.0, 2.08)
    assert body["checks"] == DAY_OF_CHECKS


def test_the_same_from_hourly_sums_once_the_checks_are_gone(api, monitor):
    a_day_with_a_deploy(monitor, ending=timedelta(days=10))
    another_checked_lately()
    tasks.roll_up_checks()
    assert not monitor.checks.exists()

    body = uptime_of(api, monitor, days=30)

    assert (body["uptime_percent"], body["maintenance_percent"]) == (100.0, 2.08)
    assert body["checks"] == DAY_OF_CHECKS


def test_hourly_sums_and_the_checks_since_add_up_with_their_marks(api, monitor):
    a_day_with_a_deploy(monitor, ending=timedelta(days=10))
    tasks.roll_up_checks()
    now = timezone.now()
    for minutes, outcome, marked in [
        (1, "down", True),
        (2, "down", False),
        (3, "up", False),
    ]:
        Check.objects.create(
            monitor=monitor,
            checked_at=now - timedelta(minutes=minutes),
            outcome=outcome,
            latency_ms=10,
            during_maintenance=marked,
        )

    body = uptime_of(api, monitor, days=30)

    # 2,883 checks, 61 in maintenance; 8 down, 7 of them in maintenance
    assert body["checks"] == DAY_OF_CHECKS + 3
    assert body["uptime_percent"] == round((2822 - 1) / 2822 * 100, 2)
    assert body["maintenance_percent"] == round(61 / 2883 * 100, 2)


def test_failures_outside_the_window_still_count(api, monitor):
    now = timezone.now()
    for minutes, outcome, marked in [
        (1, "down", False),  # an outage that began before the window: not marked
        (2, "down", True),
        (3, "up", True),
        (4, "up", False),
    ]:
        Check.objects.create(
            monitor=monitor,
            checked_at=now - timedelta(minutes=minutes),
            outcome=outcome,
            latency_ms=10,
            during_maintenance=marked,
        )

    body = uptime_of(api, monitor)

    assert (body["uptime_percent"], body["maintenance_percent"]) == (50.0, 50.0)


def test_with_every_check_in_maintenance_uptime_is_null_not_100(api, monitor):
    Check.objects.create(
        monitor=monitor, outcome="up", latency_ms=10, during_maintenance=True
    )

    body = uptime_of(api, monitor)

    assert body["uptime_percent"] is None
    assert body["maintenance_percent"] == 100.0
    assert body["checks"] == 1


@hypothesis_settings(max_examples=30, deadline=None)
@given(outcomes=st.lists(st.sampled_from(["up", "degraded", "down"]), min_size=1))
def test_without_maintenance_uptime_is_the_share_not_down(outcomes):
    """As before outcomes existed: "not ok" is "down", and degraded counts as up."""
    Monitor.objects.all().delete()  # one database transaction holds every example
    monitor = create_monitor()
    now = timezone.now()
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=now - timedelta(minutes=n),
            outcome=outcome,
            latency_ms=10,
        )
        for n, outcome in enumerate(outcomes)
    )

    summary = uptime.summarise(
        uptime.totals(Q(monitor=monitor), 7).get(monitor.pk), uptime.NO_COVERAGE
    )

    up = sum(outcome != "down" for outcome in outcomes)
    assert summary["uptime_percent"] == round(up / len(outcomes) * 100, 2)
    assert summary["maintenance_percent"] == 0.0
