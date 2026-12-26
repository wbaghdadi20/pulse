"""The reliability report's teams and monitors, in pages (docs/adr/0065, part 5):
which come first, how large a page can be, and sums that stay exact in Postgres."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import connection

from core.pagination import ReportPagination
from monitors import daily, reliability, report_sums, services
from monitors.models import DAY_MS, CheckDay, CheckHour, Monitor, MonitorTargetVersion
from teams.models import Team, TeamTargetVersion
from tests.conftest import create_monitor, create_team
from tests.monitors.test_daily_figures import alive_from, deleted_at, moved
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
# What a page must stay under (docs/adr/0065-reports-by-time.md, part 5).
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


def test_the_worst_of_equal_monitors_is_the_oldest():
    for name in ("b", "a"):
        stored_day(
            create_monitor(name=name).pk, NOV_1, eligible_h=24, judged_h=24,
            checks=30, failures=3,
        )  # fmt: skip

    organization = whole_report(month="2026-11", now=NOW)["organization"]

    assert organization["worst_monitor"]["name"] == "b"


def test_an_incident_of_a_monitor_in_no_team_adds_no_team():
    monitor = alive_from(create_monitor(), OCTOBER)
    stored_day(monitor.pk, NOV_1, eligible_h=24, judged_h=24, checks=30)
    incident(monitor, "availability", at(1, 3), at(1, 4))

    report = whole_report(month="2026-11", now=NOW)

    assert report["teams"] == []
    assert not [note for note in report["notes"] if "of the teams" in note]


def test_days_not_stored_of_one_team():
    """A monitor that left the team this morning counts for its hours there."""
    erp, web = create_team("ERP"), create_team("Web")
    for name in ("left", "stayed"):
        alive_from(create_monitor(name=name, team=erp), OCTOBER)
    moved(
        Monitor.objects.get(name="left"), web.pk, datetime(2026, 12, 10, 6, tzinfo=UTC)
    )

    def eligible(team: Team) -> dict[str, float]:
        rows = every_page(
            services.reliability_of_monitors, days=7, team=team.pk, now=NOW
        )
        return {row["name"]: row["unobserved_minutes"] for row in rows}

    assert eligible(erp) == {"left": 360.0, "stayed": 720.0}
    assert eligible(web) == {"left": 360.0}


# --- edges of the sums --------------------------------------------------------------


@pytest.mark.parametrize(("judged_h", "low"), [(21.6, 0), (21.5, 1)])
def test_a_member_observed_exactly_as_much_as_required_is_enough(judged_h, low):
    """90% of 24 hours."""
    erp = create_team("ERP")
    team_target(erp, NOV_1, "95")
    monitor = create_monitor(team=erp)
    stored_day(
        monitor.pk, NOV_1, team_id=erp.pk, eligible_h=24, judged_h=judged_h, checks=30
    )

    report = whole_report(month="2026-11", now=NOW)

    (stretch,) = report["teams"][0]["targets"]
    assert stretch["low_coverage_monitor_count"] == low
    assert stretch["met"] is (None if low else True)
    assert [note for note in report["notes"] if "of the teams" in note] == (
        [
            "Coverage is below what is required, or there was no time to observe, for "
            "1 of the teams and 1 of the monitors (`low_coverage`)."
        ]
        if low
        else []
    )


def test_an_incident_counts_only_its_time_inside_the_period():
    """One that ended after the month, one still open, and one that only touches it."""
    december = at(30, 0) + DAY
    for name, opened, resolved in (
        ("ended later", at(30, 23), december + DAY),
        ("open", at(30, 22), None),
        ("before", at(1, 0) - DAY, at(1, 0)),
        ("after", december, None),
    ):
        monitor = alive_from(create_monitor(name=name), OCTOBER)
        stored_day(monitor.pk, NOV_1, eligible_h=24, judged_h=24, checks=30)
        incident(monitor, "availability", opened, resolved)

    shown = whole_report(month="2026-11", now=NOW)["organization"]["incidents"]

    assert shown["availability"] == {
        "count": 2,
        "open": 2,
        "recovered": 0,
        "closed_by_deletion": 0,
        "total_seconds": 3 * 3600,
        "longest_seconds": 2 * 3600,
        "mean_seconds_to_resolve": None,
    }


def test_a_team_listed_only_for_an_incident_counts_as_not_observed():
    monitor = alive_from(create_monitor(team=create_team("ERP")), OCTOBER)
    stored_day(monitor.pk, NOV_1, eligible_h=24, judged_h=24, checks=30)
    incident(monitor, "availability", at(1, 3), at(1, 4))

    report = whole_report(month="2026-11", now=NOW)

    assert [(t["monitors"], t["low_coverage"]) for t in report["teams"]] == [(0, True)]
    assert any("for 1 of the teams and 0 of the" in note for note in report["notes"])


def test_the_note_on_estimated_time_names_the_day_after_the_last_one():
    monitor = create_monitor()
    for day, estimated in ((1, True), (4, True), (9, False)):
        stored_day(
            monitor.pk, date(2026, 11, day), eligible_h=24, judged_h=24, checks=30,
            time_estimated=estimated,
        )  # fmt: skip

    notes = whole_report(month="2026-11", now=NOW)["notes"]

    assert any(note.startswith("Some time before 2026-11-05 is") for note in notes)


@pytest.mark.parametrize("measured", [True, False])
def test_a_page_lists_the_monitors_that_have_a_day(measured):
    """One without a check, one deleted before the days not stored, and one with only
    an hour summed up after its deletion, its time measured or still waiting."""
    start = datetime(2026, 12, 10, tzinfo=UTC)
    for name in ("no check", "deleted before", "a check after its deletion"):
        alive_from(create_monitor(name=name), OCTOBER)
    deleted_at(Monitor.objects.get(name="deleted before"), start - DAY)
    late = Monitor.objects.get(name="a check after its deletion")
    deleted_at(late, start)
    hour = {"judged_ms": 0, "down_ms": 0, "degraded_ms": 0, "maintenance_ms": 0}
    CheckHour.objects.create(
        monitor_id=late.pk,
        hour=start + timedelta(hours=3),
        checks=1,
        failures=0,
        degraded=0,
        latency_buckets={},
        **(hour if measured else dict.fromkeys(hour)),
    )
    with_a_day = {each.monitor_id for each in daily.figures(start.date(), TODAY, NOW)}

    listed = every_page(services.reliability_of_monitors, days=7, now=NOW)

    names = {each["id"]: each["name"] for each in listed}
    # The two others have stored days of the period, or none at all.
    assert set(names) - {999_999} == with_a_day
    assert names[late.pk] == "a check after its deletion"
