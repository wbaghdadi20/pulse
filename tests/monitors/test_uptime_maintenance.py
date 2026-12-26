"""Uptime leaves out the checks run during maintenance and gives their share next to
it, from raw checks and from hourly sums alike; without maintenance it is what it
always was."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from monitors import services, tasks
from monitors.models import Check, Monitor
from tests.conftest import another_checked_lately, create_monitor
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db


@pytest.fixture
def monitor() -> Monitor:
    """Monitored since before every window here, at the interval of its checks."""
    return alive_from(
        create_monitor(interval_s=30), timezone.now() - timedelta(days=60)
    )


DAY_OF_CHECKS = 2880  # one every 30 s


def uptime_of(api, monitor, days=7):
    return api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": days}).json()


def a_day_with_a_deploy(monitor: Monitor, *, ending: timedelta) -> None:
    """Monitored since a day before `ending` ago, with a check every 30 s of that day:
    a window of 60 checks, the first 6 of them failing (a 3-minute deploy); every
    other check passes."""
    end = timezone.now() - ending
    alive_from(monitor, end - timedelta(days=1))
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

    # 30 minutes of the 25 hours monitored
    assert (body["uptime_percent"], body["maintenance_percent"]) == (100.0, 2.0)
    assert body["checks"] == DAY_OF_CHECKS


def test_the_same_from_hourly_sums_once_the_checks_are_gone(api, monitor):
    a_day_with_a_deploy(monitor, ending=timedelta(days=10))
    another_checked_lately()
    tasks.roll_up_checks()
    assert not monitor.checks.exists()

    body = uptime_of(api, monitor, days=30)

    # 30 minutes of the 11 days monitored
    assert (body["uptime_percent"], body["maintenance_percent"]) == (100.0, 0.19)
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

    assert body["checks"] == DAY_OF_CHECKS + 3
    # Of 23 hours and 30 minutes, about, 40 s down outside maintenance
    judged_s = 86_400 - 1_800 + 2 * 40
    assert body["uptime_percent"] == round((judged_s - 40) / judged_s * 100, 2)
    # 30 minutes and 40 s of 11 days
    assert body["maintenance_percent"] == round(1_840 / (11 * 86_400) * 100, 2)


def test_failures_outside_the_window_still_count(api):
    now = timezone.now()
    monitor = alive_from(create_monitor(interval_s=60), now - timedelta(minutes=4))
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

    # Four minutes, the grace after its creation left out of the first
    assert body["uptime_percent"] == pytest.approx(50 / 110 * 100, abs=0.1)
    assert body["maintenance_percent"] == pytest.approx(120 / 230 * 100, abs=0.1)


def test_with_every_check_in_maintenance_uptime_is_null_not_100(api, monitor):
    created = timezone.now() - timedelta(seconds=20)
    alive_from(monitor, created)
    Check.objects.create(
        monitor=monitor,
        checked_at=created,
        outcome="up",
        latency_ms=10,
        during_maintenance=True,
    )

    body = uptime_of(api, monitor)

    assert body["uptime_percent"] is None
    assert body["maintenance_percent"] == 100.0
    assert body["checks"] == 1


@hypothesis_settings(max_examples=30, deadline=None)
@given(outcomes=st.lists(st.sampled_from(["up", "degraded", "down"]), min_size=1))
def test_without_maintenance_uptime_is_the_share_of_time_not_down(outcomes):
    """Degraded counts as up. At one interval with none lost, that is the share of
    checks that uptime was before (docs/adr/0065)."""
    Monitor.objects.all().delete()  # one database transaction holds every example
    now = timezone.now()
    monitor = alive_from(create_monitor(interval_s=60), now - timedelta(days=2))
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=now - timedelta(minutes=n + 2),
            outcome=outcome,
            latency_ms=10,
        )
        for n, outcome in enumerate(outcomes)
    )
    # Ends the last one's time a minute after it.
    Check.objects.create(
        monitor=monitor,
        checked_at=now - timedelta(minutes=1),
        outcome="invalid",
        latency_ms=1,
    )

    answer = services.get_uptime(monitor, 7, now)

    up = sum(outcome != "down" for outcome in outcomes)
    assert answer["uptime_percent"] == round(up / len(outcomes) * 100, 2)
    assert answer["maintenance_percent"] == 0.0
