"""The coverage a period requires (docs/adr/0065, part 4): each day keeps the setting
it was stored with, so changing PULSE_LOW_COVERAGE_PERCENT moves no past verdict."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from core.db import violated_constraint
from monitors import daily, retention
from monitors.models import CheckDay, Monitor
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import alive_from
from tests.monitors.test_reliability import (
    NOV_1,
    NOV_2,
    OCTOBER,
    all_rolled_until,
    day_row,
    monitor_target,
    november_report,
)
from tests.monitors.test_timeline import every
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
MINUTES_A_DAY = 1247.9  # 86.66% observed: 37,437 of November's 43,200


@pytest.fixture
def monitor() -> Monitor:
    monitor = alive_from(create_monitor(name="shop"), OCTOBER)
    monitor_target(monitor, OCTOBER.date(), "99")
    all_rolled_until(date(2026, 12, 9))
    return monitor


def a_november(
    monitor: Monitor, minutes: float = MINUTES_A_DAY, **first_half: float
) -> None:
    """A line of 90 for the first 15 days, of 80 for the others."""
    for n in range(30):
        day_row(
            monitor,
            NOV_1 + n * DAY,
            checks=1000,
            judged_h=minutes / 60,
            coverage_line=90 if n < 15 else 80,
            **(first_half if n < 15 else {}),
        )


def required(figures: dict[str, Any]) -> tuple[float | None, bool]:
    return figures["coverage_required_percent"], figures["low_coverage"]


@pytest.mark.parametrize("setting", [90, 50, 95, 100])
def test_a_month_requires_what_each_of_its_days_was_stored_with(
    monitor, settings, setting
):
    a_november(monitor)
    settings.PULSE_LOW_COVERAGE_PERCENT = setting

    answer = november_report()

    (shown,) = answer["monitors"]
    assert shown["coverage_percent"] == 86.65
    assert required(shown) == required(answer["organization"]) == (85.0, False)
    assert shown["targets"][0]["met"] is True
    assert not any("coverage is below" in note for note in answer["notes"])


def test_a_month_observed_less_than_its_days_required_has_no_verdict(monitor, settings):
    """81%: enough for the last day's line, not for the month's."""
    a_november(monitor, minutes=0.81 * 24 * 60)
    settings.PULSE_LOW_COVERAGE_PERCENT = 50

    answer = november_report()

    (shown,) = answer["monitors"]
    assert required(shown) == (85.0, True)
    (target,) = shown["targets"]
    assert (target["met"], target["reason"]) == (None, "insufficient_coverage")
    assert (
        "The organization: coverage is below the 85% required for this period."
        in answer["notes"]
    )


def test_a_day_weighs_its_time_outside_maintenance(monitor):
    a_november(monitor, minutes=720, eligible_h=12, maintenance_h=12)

    assert required(november_report()["monitors"][0]) == (83.33, True)


@pytest.mark.parametrize(("missing_ms", "low"), [(0, False), (1, True)])
def test_coverage_exactly_at_what_is_required_is_enough(monitor, missing_ms, low):
    day_row(monitor, NOV_1, checks=10, judged_h=21.6, coverage_line=90)
    CheckDay.objects.filter(monitor_id=monitor.pk).update(
        judged_ms=CheckDay.objects.get(monitor_id=monitor.pk).judged_ms - missing_ms
    )

    assert required(november_report()["monitors"][0]) == (90.0, low)


def test_a_team_and_the_organization_weigh_the_time_of_all_their_monitors(monitor):
    erp = create_team("ERP")
    for name, day, line, hours in (("one", NOV_1, 90, 24), ("two", NOV_2, 50, 8)):
        each = alive_from(create_monitor(name=name, team=erp), OCTOBER)
        day_row(each, day, erp, checks=10, eligible_h=hours, judged_h=hours * 0.8,
                coverage_line=line)  # fmt: skip
    day_row(monitor, NOV_1, checks=10, coverage_line=60)

    answer = november_report()

    # (24 x 90 + 8 x 50) / 32, and with 24 x 60 / 56
    assert required(answer["teams"][0]) == (80.0, False)
    assert required(answer["organization"]) == (71.42, False)
    assert [required(each) for each in answer["monitors"]] == [
        (90.0, True),
        (60.0, False),
        (50.0, False),
    ]


def test_without_time_to_observe_nothing_is_required_and_the_note_says_why(monitor):
    day_row(monitor, NOV_1, eligible_h=0, maintenance_h=24, judged_h=0)

    answer = november_report()

    assert required(answer["monitors"][0]) == (None, True)
    assert "The organization: it had no time to observe." in answer["notes"]


# --- where a day's line comes from ------------------------------------------------------


NOW = datetime(2026, 11, 13, 0, 30, tzinfo=UTC)
CREATED = datetime(2026, 11, 10, tzinfo=UTC)


@pytest.fixture
def checked() -> Monitor:
    """Three complete days, the 10th to the 12th, not stored yet."""
    monitor = alive_from(create_monitor(name="erp", interval_s=3600), CREATED)
    every(monitor, 3600, "2026-11-10T00:00:10", "2026-11-13T00:00:10")
    return monitor


def lines(read: Callable[[], Any]) -> list[tuple[int, int]]:
    return [(each.day.day, each.coverage_line) for each in read()]


def test_a_day_keeps_the_setting_it_was_stored_with(checked, settings):
    def stored() -> Any:
        return CheckDay.objects.order_by("day")

    settings.PULSE_LOW_COVERAGE_PERCENT = 80
    retention.roll_up(NOW - DAY)
    assert daily.roll_up_days(NOW - DAY) == 2

    settings.PULSE_LOW_COVERAGE_PERCENT = 95
    retention.roll_up(NOW)
    assert daily.roll_up_days(NOW) == 1
    assert daily.roll_up_days(NOW) == 0

    assert lines(stored) == [(10, 80), (11, 80), (12, 95)]


def test_a_day_not_stored_yet_takes_the_setting_of_now(checked, settings):
    settings.PULSE_LOW_COVERAGE_PERCENT = 80
    retention.roll_up(NOW - DAY)
    daily.roll_up_days(NOW - DAY)

    settings.PULSE_LOW_COVERAGE_PERCENT = 95
    first, last = date(2026, 11, 12), date(2026, 11, 12)
    assert lines(lambda: daily.figures(first, last, NOW)) == [(12, 95)]
    before = whole_report(days=7, now=NOW)
    # ((48 h - 10 s) x 80 + 24.5 h x 95) / (72.5 h - 10 s)
    assert required(before["monitors"][0]) == (85.06, False)

    retention.roll_up(NOW)
    daily.roll_up_days(NOW)

    assert whole_report(days=7, now=NOW) == before


@pytest.mark.parametrize("line", [49, 101])
def test_the_database_refuses_a_line_no_setting_can_have(monitor, line):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        day_row(monitor, NOV_1, coverage_line=line)

    assert violated_constraint(refused.value) == "ck_check_day_coverage_line"
