"""The reliability report's teams and monitors, in pages (docs/adr/0065, part 5):
which come first, how large a page can be, and sums that stay exact in Postgres."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import connection

from core.pagination import ReportPagination
from monitors import reliability, report_sums, services
from monitors.models import DAY_MS, CheckDay, Monitor, MonitorTargetVersion
from teams.models import Team, TeamTargetVersion
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import alive_from, moved
from tests.monitors.test_reliability import (
    NOV_1,
    OCTOBER,
    all_rolled_until,
    at,
    day_row,
    incident,
    stored_day,
    team_target,
)
from tests.monitors.whole_report import every_page, whole_report

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
DAY = timedelta(days=1)
# From this many bytes on, an answer waits for one of the few places for large ones.
LARGE_ANSWER = 2_000_000


@pytest.fixture(autouse=True)
def stored() -> None:
    all_rolled_until(date(2026, 12, 9))


def read(client: Any, part: str, **query: Any) -> dict[str, Any]:
    answer = client.get(f"/reliability/{part}/", {"month": "2026-11", **query})
    assert answer.status_code == 200, answer.content
    found: dict[str, Any] = answer.json()
    return found


@pytest.fixture
def in_november(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "timezone", SimpleNamespace(now=lambda: NOW))


# --- order and pages ----------------------------------------------------------------


def test_monitors_come_by_name_then_id_the_purged_last(api, in_november):
    for name in ["shop", "api", "Web"]:
        day_row(create_monitor(name=name), NOV_1)
    for purged in (900_002, 900_001):
        stored_day(purged, NOV_1, eligible_h=1)

    pages = [read(api, "monitors", limit=2, offset=offset) for offset in (0, 2, 4, 6)]

    assert [each["count"] for each in pages] == [5, 5, 5, 5]
    assert [
        [row["name"] or row["id"] for row in each["results"]] for each in pages
    ] == [
        ["Web", "api"],
        ["shop", 900_001],
        [900_002],
        [],
    ]
    assert "offset=2" in pages[0]["next"] and pages[0]["previous"] is None
    assert pages[2]["next"] is None


def test_teams_come_by_name_then_id_the_deleted_last(api, in_november):
    monitor = create_monitor()
    for name in ["Web", "ERP"]:
        day_row(monitor, NOV_1, create_team(name))
    for deleted in (900_002, 900_001):
        stored_day(monitor.pk, NOV_1, team_id=deleted, eligible_h=1)

    first, second = (read(api, "teams", limit=3, offset=offset) for offset in (0, 3))

    assert (first["count"], second["count"]) == (4, 4)
    assert [row["name"] or row["id"] for row in first["results"]] == [
        "ERP",
        "Web",
        900_001,
    ]
    assert [row["id"] for row in second["results"]] == [900_002]


@pytest.mark.parametrize("part", ["teams", "monitors"])
def test_a_page_past_any_end_is_empty(api, in_november, part):
    day_row(create_monitor(), NOV_1, create_team("ERP"))

    for offset in (1, 10**30):
        assert read(api, part, offset=offset)["results"] == []
    assert read(api, part, offset=10**30)["count"] == 1


def test_a_teams_figures_cover_all_its_monitors_whatever_the_page(api, in_november):
    erp = create_team("ERP")
    team_target(erp, NOV_1, "99")
    for n in range(50):
        monitor = create_monitor(name=f"m{n:02}", team=erp)
        stored_day(
            monitor.pk, NOV_1, team_id=erp.pk, eligible_h=24, judged_h=24,
            checks=100, failures=n % 2 * 4,
        )  # fmt: skip

    (team,) = read(api, "teams", limit=1)["results"]
    monitors = read(api, "monitors", team=erp.pk, limit=100)

    assert (team["monitors"], team["availability_percent"]) == (50, "98.00")
    assert team["targets"][0]["met"] is False
    assert (monitors["count"], len(monitors["results"])) == (50, 40)


# --- bounds -------------------------------------------------------------------------


def test_the_largest_page_stays_under_the_size_of_a_large_answer(api, monkeypatch):
    """Every target changed every day of the longest period, and more monitors
    observed too little than a stretch names."""
    monkeypatch.setattr(services, "timezone", SimpleNamespace(now=lambda: NOW))
    most = ReportPagination.max_limit
    teams = Team.objects.bulk_create(
        Team(name=f"{n:03}" + "é" * 97) for n in range(most)
    )
    monitors = Monitor.objects.bulk_create(
        Monitor(
            name=f"{n:03}" + "é" * 97,
            url="http://example.com/",
            timeout_s=5,
            interval_s=60,
        )
        for n in range(most)
    )
    in_period = [TODAY - back * DAY for back in range(90)]
    CheckDay.objects.bulk_create(
        CheckDay(
            monitor_id=pk,
            team_id=teams[n % most].pk,
            day=day,
            eligible_ms=DAY_MS,
            judged_ms=70_000_001,
            down_ms=1_234_567,
            degraded_ms=0,
            maintenance_ms=0,
            checks_due=1440,
            **dict.fromkeys(
                [
                    "checks",
                    "failures",
                    "degraded",
                    "maintenance_checks",
                    "maintenance_failures",
                    "maintenance_degraded",
                ],
                0,
            ),
        )
        for n, pk in enumerate(
            [each.pk for each in monitors]
            + [90_000_000 + n for n in range(most * report_sums.LOW_NAMED)]
        )
        for day in in_period
    )
    MonitorTargetVersion.objects.bulk_create(
        MonitorTargetVersion(
            monitor_id=each.pk,
            effective_from=day,
            availability_target=Decimal("99.999") - day.day % 2,
        )
        for each in monitors
        for day in in_period
    )
    TeamTargetVersion.objects.bulk_create(
        TeamTargetVersion(
            team_id=each.pk,
            effective_from=day,
            availability_target=Decimal("99.999") - day.day % 2,
        )
        for each in teams
        for day in in_period
    )

    for part in ("teams", "monitors"):
        answer = api.get(f"/reliability/{part}/", {"days": 90, "limit": 1000})

        rows = answer.json()["results"]
        assert [len(row["targets"]) for row in rows] == [90] * most
        assert 1_000_000 < len(answer.content) < LARGE_ANSWER
        if part == "teams":
            named = rows[0]["targets"][0]
            assert len(named["low_coverage_monitors"]) == report_sums.LOW_NAMED
            assert named["low_coverage_monitor_count"] == report_sums.LOW_NAMED + 1


def test_a_statement_that_takes_too_long_is_a_503(api, monkeypatch):
    monkeypatch.setattr(reliability, "STATEMENT_MS", 100)
    monkeypatch.setattr(report_sums, "ORGANIZATION", "SELECT pg_sleep(5)")
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        before = cursor.fetchone()

    answer = api.get("/reliability/")

    assert answer.status_code == 503
    assert answer["Retry-After"] == "60"
    assert "took too long" in answer.json()["detail"]
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone() == before


# --- sums ---------------------------------------------------------------------------


def test_shares_that_add_up_to_exactly_the_target_meet_it():
    """Three of four monitors down a fifteenth of the time, which no decimal writes
    exactly: together a twentieth."""
    erp = create_team("ERP")
    team_target(erp, NOV_1, "95")
    for down in (2, 2, 2, 0):
        monitor = create_monitor(name=f"m{Monitor.objects.count()}", team=erp)
        stored_day(
            monitor.pk, NOV_1, team_id=erp.pk, eligible_h=24, judged_h=24,
            checks=30, failures=down,
        )  # fmt: skip

    (team,) = whole_report(month="2026-11", now=NOW)["teams"]

    assert team["availability_percent"] == "95.00"
    (stretch,) = team["targets"]
    assert (stretch["met"], stretch["budget_used_percent"]) == (True, 100.0)


def test_an_incident_of_a_monitor_in_no_team_adds_no_team():
    monitor = alive_from(create_monitor(), OCTOBER)
    stored_day(monitor.pk, NOV_1, eligible_h=24, judged_h=24, checks=30)
    incident(monitor, "availability", at(1, 3), at(1, 4))

    report = whole_report(month="2026-11", now=NOW)

    assert report["teams"] == []
    assert not [note for note in report["notes"] if "of the teams" in note]


@pytest.mark.parametrize("most_given", [0, 1, 5_000])
def test_days_not_stored_are_the_same_however_many_monitors_a_team_has(
    monkeypatch, most_given
):
    """A monitor that left the team this morning counts for its hours there."""
    erp, web = create_team("ERP"), create_team("Web")
    for name in ("left", "stayed"):
        alive_from(create_monitor(name=name, team=erp), OCTOBER)
    moved(
        Monitor.objects.get(name="left"), web.pk, datetime(2026, 12, 10, 6, tzinfo=UTC)
    )
    monkeypatch.setattr(report_sums, "MOST_GIVEN", most_given)

    def eligible(team: Team) -> dict[str, float]:
        rows = every_page(
            services.reliability_of_monitors, days=7, team=team.pk, now=NOW
        )
        return {row["name"]: row["unobserved_minutes"] for row in rows}

    assert eligible(erp) == {"left": 360.0, "stayed": 720.0}
    assert eligible(web) == {"left": 360.0}
