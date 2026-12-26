"""One verdict for each stretch of days with one target (docs/adr/0065, part 3): what a
later change can no longer move, and a team without a verdict while Pulse observed one
of its monitors too little."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from monitors import daily, purge, retention
from monitors.models import CheckDay, Monitor
from teams.models import Team, TeamTargetVersion
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import alive_from, moved
from tests.monitors.test_reliability import (
    NOV_1,
    OCTOBER,
    all_rolled_until,
    at,
    by_name,
    day_row,
    monitor_target,
    november_report,
    stored_day,
    team_target,
)
from tests.monitors.test_timeline import every
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)


def november(day: int) -> date:
    return date(2026, 11, day)


def an_old_monitor(name: str = "shop", **fields: Any) -> Monitor:
    return alive_from(create_monitor(name=name, **fields), OCTOBER)


def days(monitor: Monitor, first: int, last: int, team: Any = None, **row: Any) -> None:
    for day in range(first, last + 1):
        day_row(monitor, november(day), team, **{"checks": 1000, **row})


def verdicts(figures: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (each["from"].day, each["to"].day, each["availability_target"], each["met"])
        for each in figures["targets"]
    ]


@pytest.fixture(autouse=True)
def december() -> None:
    all_rolled_until(date(2026, 12, 9))


# --- stretches --------------------------------------------------------------------------


def test_two_targets_in_a_month_give_two_verdicts_never_an_average():
    """15 days at 99.9 and 15 at 99.5, with one bad day in each."""
    shop = an_old_monitor()
    monitor_target(shop, date(2026, 10, 5), "99.9")
    monitor_target(shop, november(16), "99.5")
    for first, last in ((1, 15), (16, 30)):
        days(shop, first, first, failures=30)
        days(shop, first + 1, last)

    (shown,) = november_report()["monitors"]

    assert verdicts(shown) == [(1, 15, "99.900", False), (16, 30, "99.500", True)]
    one, two = shown["targets"]
    # 30 of 15,000 checks' time down: 0.2%, twice and two fifths of what is allowed.
    assert one == {
        "from": november(1),
        "to": november(15),
        "availability_target": "99.900",
        "met": False,
        "reason": None,
        "budget_used_percent": 200.0,
        "budget_percent_left": -100.0,
        "availability_ratio": 0.998,
        "availability_percent": "99.80",
        "coverage_percent": 100.0,
        "coverage_required_percent": 90.0,
        "low_coverage": False,
        "budget_minutes": 21.6,
        "down_minutes": 43.2,
        "unobserved_minutes": 0,
    }
    assert (two["budget_used_percent"], two["budget_minutes"]) == (40.0, 108.0)


def test_days_without_a_target_are_not_judged():
    shop = an_old_monitor()
    monitor_target(shop, november(3), "99")
    monitor_target(shop, november(10), None)
    monitor_target(shop, november(20), "95")
    days(shop, 1, 30)

    (shown,) = november_report()["monitors"]

    assert verdicts(shown) == [(3, 9, "99.000", True), (20, 30, "95.000", True)]


def test_a_stretch_without_a_day_of_the_monitor_is_not_listed():
    shop = an_old_monitor()
    monitor_target(shop, november(1), "99")
    monitor_target(shop, november(20), "95")
    days(shop, 1, 10)

    (shown,) = november_report()["monitors"]

    assert verdicts(shown) == [(1, 19, "99.000", True)]


def test_a_target_never_set_gives_an_empty_list():
    days(an_old_monitor(), 1, 2)

    assert november_report()["monitors"][0]["targets"] == []


def test_february_of_a_leap_year_has_its_29th():
    now = datetime(2028, 3, 10, 12, tzinfo=UTC)
    shop = an_old_monitor()
    monitor_target(shop, date(2027, 12, 1), "99")
    monitor_target(shop, date(2028, 2, 29), "95")
    for day in range(1, 30):
        day_row(shop, date(2028, 2, day), checks=10, failures=int(day == 29))
    stored_day(999_999, date(2028, 3, 9))

    answer = whole_report(month="2028-02", now=now)

    (shown,) = answer["monitors"]
    assert verdicts(shown) == [(1, 28, "99.000", True), (29, 29, "95.000", False)]


def test_days_not_stored_yet_are_judged_by_the_target_of_their_day():
    created = datetime(2026, 11, 11, tzinfo=UTC)
    now = datetime(2026, 11, 13, 0, 30, tzinfo=UTC)
    CheckDay.objects.all().delete()
    shop = alive_from(create_monitor(name="shop", interval_s=3600), created)
    every(shop, 3600, "2026-11-11T00:00:10", "2026-11-12T00:00:10")
    every(shop, 3600, "2026-11-12T00:00:10", "2026-11-13T00:00:10", "down")
    monitor_target(shop, november(11), "99")
    monitor_target(shop, november(12), "95")

    live = whole_report(days=7, now=now)
    retention.roll_up(now)
    daily.roll_up_days(now)

    assert verdicts(live["monitors"][0]) == [
        (11, 11, "99.000", True),
        (12, 13, "95.000", False),
    ]
    assert whole_report(days=7, now=now) == live


def test_availability_exactly_at_the_target_meets_it():
    shop = an_old_monitor()
    monitor_target(shop, november(1), "99.9")
    days(shop, 1, 1, failures=1)

    assert verdicts(november_report()["monitors"][0]) == [(1, 30, "99.900", True)]


# --- what no later change moves ---------------------------------------------------------


def test_changing_a_target_changes_no_past_verdict(api):
    shop = an_old_monitor()
    erp = create_team("ERP")
    batch = an_old_monitor("batch", team=erp)
    monitor_target(shop, OCTOBER.date(), "99.9")
    team_target(erp, OCTOBER.date(), "99.9")
    days(shop, 1, 30)
    days(batch, 1, 30, erp)
    before = november_report()

    for url in (f"/monitors/{shop.pk}/", f"/teams/{erp.pk}/"):
        for target in ("99.99", "90", None):
            answer = api.patch(url, {"availability_target": target}, format="json")
            assert answer.status_code == 200
            assert november_report() == before


def test_a_purge_and_a_deleted_team_keep_their_verdicts(api):
    web = create_team("Web")
    shop = an_old_monitor(team=web)
    monitor_target(shop, OCTOBER.date(), "99.5")
    team_target(web, OCTOBER.date(), "99.5")
    days(shop, 1, 2, web, failures=1)
    before = november_report()
    Monitor.all_objects.filter(pk=shop.pk).update(
        deleted_at=at(15, 10), purge_after=at(22, 10)
    )

    purge.purge(shop.pk)
    assert api.delete(f"/teams/{web.pk}/").status_code == 204

    after = november_report()
    assert not Monitor.all_objects.filter(pk=shop.pk).exists()
    assert after["monitors"][0]["name"] is None
    assert after["teams"][0]["name"] is None
    assert len(after["monitors"][0]["targets"]) == 1
    assert after["monitors"][0]["targets"] == before["monitors"][0]["targets"]
    assert after["teams"][0]["targets"] == before["teams"][0]["targets"]


def test_a_setting_an_interval_and_a_move_change_no_past_verdict(settings, api):
    erp, web = create_team("ERP"), create_team("Web")
    shop = an_old_monitor(team=erp, interval_s=60)
    monitor_target(shop, OCTOBER.date(), "99.5")
    team_target(erp, OCTOBER.date(), "99.5")
    days(shop, 1, 30, erp, judged_h=22)
    before = november_report()

    settings.PULSE_LOW_COVERAGE_PERCENT = 100
    changed = {"interval_s": 3600, "team_id": web.pk}
    answer = api.patch(f"/monitors/{shop.pk}/", changed, format="json")
    assert answer.status_code == 200

    assert november_report() == before


def test_another_organizations_targets_judge_nothing_here(acme, globex):
    shop = an_old_monitor()
    days(shop, 1, 2)
    with globex:
        monitor_target(shop, OCTOBER.date(), "99")

    assert november_report()["monitors"][0]["targets"] == []


# --- a team and its members -------------------------------------------------------------


@pytest.fixture
def erp() -> Team:
    """Nine monitors fully observed, down for 0.55% of the time."""
    erp = create_team("ERP")
    team_target(erp, OCTOBER.date(), "99.5")
    for n in range(9):
        days(an_old_monitor(f"full-{n}", team=erp), 1, 1, erp, checks=2000, failures=11)
    return erp


def test_a_member_observed_too_little_leaves_the_team_without_a_verdict(erp):
    """It lifts the mean to 99.505%, above the target, on a tenth of its time."""
    sparse = an_old_monitor("sparse", team=erp)
    days(sparse, 1, 1, erp, judged_h=2.4)

    answer = november_report()

    (team,) = answer["teams"]
    assert team["low_coverage"] is False
    (item,) = team["targets"]
    assert item == {
        "from": november(1),
        "to": november(30),
        "availability_target": "99.500",
        "met": None,
        "reason": "insufficient_coverage",
        "budget_used_percent": 99.0,
        "budget_percent_left": 1.0,
        "availability_ratio": 0.99505,
        "availability_percent": "99.50",
        "coverage_percent": 91.0,
        "coverage_required_percent": 90.0,
        "low_coverage": False,
        "low_coverage_monitors": [sparse.pk],
        "low_coverage_monitor_count": 1,
    }


def test_a_member_nobody_saw_leaves_the_team_without_a_verdict(erp):
    """Only checks without a result: it is not in the mean, and still counts."""
    dark = an_old_monitor("dark", team=erp)
    days(dark, 1, 1, erp, checks=0, invalid_checks=1440, judged_h=0)
    TeamTargetVersion.objects.update(availability_target=Decimal("99"))

    ((item,),) = [each["targets"] for each in november_report()["teams"]]

    assert (item["met"], item["reason"]) == (None, "insufficient_coverage")
    assert item["availability_ratio"] == 0.9945
    assert item["low_coverage_monitors"] == [dark.pk]


def test_a_member_in_maintenance_all_the_time_does_not_stop_the_verdict(erp):
    resting = an_old_monitor("resting", team=erp)
    days(resting, 1, 1, erp, maintenance_checks=1000, eligible_h=0,
         maintenance_h=24, judged_h=0)  # fmt: skip

    ((item,),) = [each["targets"] for each in november_report()["teams"]]

    assert (item["met"], item["low_coverage_monitors"]) == (False, [])


def test_a_team_all_in_maintenance_has_no_verdict_and_names_nobody():
    web = create_team("Web")
    team_target(web, OCTOBER.date(), "99")
    days(an_old_monitor(team=web), 1, 1, web, maintenance_checks=1000, eligible_h=0,
         maintenance_h=24, judged_h=0)  # fmt: skip

    ((item,),) = [each["targets"] for each in november_report()["teams"]]

    assert (item["met"], item["reason"]) == (None, "insufficient_coverage")
    assert (item["availability_ratio"], item["coverage_percent"]) == (None, None)
    assert item["low_coverage_monitors"] == []


def test_a_member_stops_only_the_stretch_it_was_not_observed_in(erp):
    team_target(erp, november(10), "99")
    late = an_old_monitor("late", team=erp)
    days(late, 1, 1, erp)
    days(late, 10, 10, erp, judged_h=1)

    (team,) = november_report()["teams"]

    assert verdicts(team) == [(1, 9, "99.500", True), (10, 30, "99.000", None)]
    assert [each["low_coverage_monitors"] for each in team["targets"]] == [
        [],
        [late.pk],
    ]


def test_a_moved_monitor_counts_in_each_team_for_its_time_there():
    """Down in ERP only; its own target judges both parts together."""
    erp, web = create_team("ERP"), create_team("Web")
    shop = an_old_monitor(team=erp)
    moved(shop, web.pk, at(2, 0))
    for team in (erp, web):
        team_target(team, OCTOBER.date(), "99")
    monitor_target(shop, OCTOBER.date(), "99")
    days(shop, 1, 1, erp, failures=30)
    days(shop, 2, 2, web)

    answer = november_report()
    in_web = november_report(team=web.pk)

    teams = {each["name"]: verdicts(each) for each in answer["teams"]}
    assert teams == {
        "ERP": [(1, 30, "99.000", False)],
        "Web": [(1, 30, "99.000", True)],
    }
    assert verdicts(by_name(answer)["shop"]) == [(1, 30, "99.000", False)]
    assert verdicts(by_name(in_web)["shop"]) == [(1, 30, "99.000", True)]


# --- estimated time ---------------------------------------------------------------------


def test_no_verdict_rests_on_estimated_time():
    """Left by a rollback to v0.2.0 after the target was set: the stretch with such a
    day has none, its figures stay; the other stretch has one."""
    web = create_team("Web")
    shop, other = an_old_monitor(team=web), an_old_monitor("other", team=web)
    for since, target in ((NOV_1, "99"), (november(10), "98")):
        monitor_target(shop, since, target)
        team_target(web, since, target)
    days(shop, 1, 1, web, time_estimated=True)
    days(shop, 2, 12, web)
    days(other, 1, 12, web)

    answer = november_report()

    for shown in (by_name(answer)["shop"], *answer["teams"]):
        assert verdicts(shown) == [(1, 9, "99.000", None), (10, 30, "98.000", True)]
        assert [each["reason"] for each in shown["targets"]] == ["estimated_time", None]
        assert shown["targets"][0]["budget_used_percent"] == 0
