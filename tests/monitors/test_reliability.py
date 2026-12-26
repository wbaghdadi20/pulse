"""The reliability report (monitors/reliability.py, docs/adr/0055) over a set of
daily rows and incidents whose every figure is computed by hand below: November
2026 for five monitors in ERP, Web and no team, one of them moved, one deleted."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from core.db import database_clock
from core.errors import InvalidInputError
from monitors import (
    daily,
    incident_rules,
    latency,
    report_sums,
    report_time,
    retention,
    services,
)
from monitors.errors import DaysNotStoredYet
from monitors.models import (
    HOUR_MS,
    Check,
    CheckDay,
    CheckHour,
    Incident,
    IncidentSummary,
    Monitor,
    MonitorTargetVersion,
    MonitorTeamPeriod,
    PurgedMonitor,
)
from monitors.reliability import NOTES, PURGED_NOTE, percent_text
from monitors.report_sums import Sums
from monitors.targets import judge_monitor, judge_team
from monitors.uptime import Time
from teams.errors import UnknownTeam
from teams.models import Team, TeamTargetVersion
from tests.conftest import create_monitor, create_team
from tests.core.test_openapi import documented, generate, shape
from tests.monitors.test_daily_figures import (
    alive_from,
    checks_every_minute,
    deleted_at,
    moved,
    restored_at,
)
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OCTOBER = datetime(2026, 10, 1, tzinfo=UTC)
NOV_1 = date(2026, 11, 1)
NOV_2 = date(2026, 11, 2)


def at(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def day_row(
    monitor: Monitor,
    day: date,
    team: Any = None,
    *,
    eligible_h: float = 24,
    maintenance_h: float = 0,
    judged_h: float = 24,
    **counts: Any,
) -> None:
    """Its judged hours are shared evenly by its judged checks."""
    stored_day(
        monitor.pk,
        day,
        team_id=team.pk if team else None,
        eligible_h=eligible_h,
        maintenance_h=maintenance_h,
        judged_h=judged_h,
        **counts,
    )


def stored_day(
    monitor_id: int,
    day: date,
    *,
    team_id: int | None = None,
    eligible_h: float = 0,
    maintenance_h: float = 0,
    judged_h: float = 0,
    **given: Any,
) -> None:
    counts = {
        "checks": 0,
        "failures": 0,
        "degraded": 0,
        "maintenance_checks": 0,
        "maintenance_failures": 0,
        "maintenance_degraded": 0,
        **given,
    }
    judged_ms = round(judged_h * HOUR_MS)
    judged = counts["checks"] - counts["maintenance_checks"]
    down = counts["failures"] - counts["maintenance_failures"]
    slow = counts["degraded"] - counts["maintenance_degraded"]
    CheckDay.objects.create(
        monitor_id=monitor_id,
        day=day,
        team_id=team_id,
        **{
            "eligible_ms": round(eligible_h * HOUR_MS),
            "maintenance_ms": round(maintenance_h * HOUR_MS),
            "judged_ms": judged_ms,
            "down_ms": judged_ms * down // judged if judged else 0,
            "degraded_ms": judged_ms * slow // judged if judged else 0,
            "checks_due": counts["checks"],
            **counts,
        },
    )


def all_rolled_until(day: date) -> None:
    """A row of another monitor: every day up to `day` counts as stored."""
    stored_day(999_999, day)


def incident(
    monitor: Monitor,
    kind: str,
    opened: datetime,
    resolved: datetime | None,
    closed_reason: str | None = None,
) -> None:
    Incident.objects.create(
        monitor=monitor,
        kind=kind,
        opened_at=opened,
        resolved_at=resolved,
        closed_reason=closed_reason,
    )


def kind(**figures: Any) -> dict[str, Any]:
    return {
        "count": 0,
        "open": 0,
        "recovered": 0,
        "closed_by_deletion": 0,
        "total_seconds": 0,
        "longest_seconds": 0,
        "mean_seconds_to_resolve": None,
        **figures,
    }


NONE = kind()
TWO_HOURS = 7200


def p95(bucket: int) -> int:
    return round(latency.value_of(bucket))


@pytest.fixture
def november() -> dict[str, Any]:
    """Five monitors, alive since October:
    - erp-api (ERP, 30 s): two days, 240 down and 120 degraded of 5,760; an outage
      of 2 h, and a slow spell from 31 October 22:00 to 1 November 02:00.
    - erp-batch (ERP, 5 min): one day with an hour of maintenance and 3 hours
      without checks; an outage open from 30 November 23:00.
    - shop (Web): deleted on 2 November at 10:00; an outage of 2 h, and a slow spell
      closed by the deletion.
    - payroll: ERP, then Web from 2 November 14:00; an outage of 1 h in ERP, a slow
      spell of 1 h in Web from 14:00:01.
    - intranet (no team): one day all in maintenance."""
    erp, web = create_team("ERP"), create_team("Web")
    m = {
        "erp-api": create_monitor(name="erp-api", team=erp, interval_s=30),
        "erp-batch": create_monitor(name="erp-batch", team=erp, interval_s=300),
        "shop": create_monitor(name="shop", team=web, interval_s=300),
        "payroll": create_monitor(name="payroll", team=erp, interval_s=300),
        "intranet": create_monitor(name="intranet", interval_s=300),
    }
    for monitor in m.values():
        alive_from(monitor, OCTOBER)
    moved(m["payroll"], web.pk, at(2, 14))
    Monitor.all_objects.filter(pk=m["shop"].pk).update(
        deleted_at=at(2, 10), purge_after=at(9, 10)
    )

    api = m["erp-api"]
    day_row(api, NOV_1, erp, checks=2880, failures=240, degraded=100,
            latency_buckets={"48": 2640, "60": 240},
            error_counts={"timeout": 200, "connection": 40})  # fmt: skip
    day_row(api, NOV_2, erp, checks=2880, degraded=20, latency_buckets={"48": 2880})
    day_row(m["erp-batch"], NOV_1, erp, checks=288, failures=2,
            maintenance_checks=12, maintenance_failures=2, eligible_h=23,
            maintenance_h=1, judged_h=20, latency_buckets={"40": 288})  # fmt: skip
    day_row(m["shop"], NOV_1, web, checks=288, failures=24,
            latency_buckets={"50": 288}, error_counts={"wrong_status": 24})  # fmt: skip
    day_row(m["shop"], NOV_2, web, checks=120, eligible_h=10, judged_h=10,
            latency_buckets={"50": 120})  # fmt: skip
    day_row(m["payroll"], NOV_1, erp, checks=288, failures=12,
            latency_buckets={"45": 288}, error_counts={"timeout": 12})  # fmt: skip
    day_row(m["payroll"], NOV_2, erp, checks=168, eligible_h=14,
            judged_h=14, latency_buckets={"45": 168})  # fmt: skip
    day_row(m["payroll"], NOV_2, web, checks=120, eligible_h=10,
            judged_h=10, latency_buckets={"45": 120})  # fmt: skip
    day_row(m["intranet"], NOV_1, None, checks=288, maintenance_checks=288,
            eligible_h=0, maintenance_h=24, judged_h=0,
            latency_buckets={"40": 288})  # fmt: skip
    all_rolled_until(date(2026, 12, 9))

    incident(api, "availability", at(1, 3), at(1, 5))
    incident(api, "latency", datetime(2026, 10, 31, 22, tzinfo=UTC), at(1, 2))
    incident(m["erp-batch"], "availability", at(30, 23), None)
    incident(m["shop"], "availability", at(1, 20), at(1, 22))
    incident(m["shop"], "latency", at(2, 9), at(2, 10), "monitor_deleted")
    incident(m["payroll"], "availability", at(1, 6), at(1, 7))
    incident(m["payroll"], "latency", at(2, 14, 0, 1), at(2, 15, 0, 1))
    return {"monitors": m, "erp": erp, "web": web}


def november_report(team: Any = None) -> dict[str, Any]:
    return whole_report(month="2026-11", team=team, now=NOW)


def monitor_target(monitor: Monitor, since: date, target: str | None) -> None:
    MonitorTargetVersion.objects.create(
        monitor_id=monitor.pk,
        effective_from=since,
        availability_target=target and Decimal(target),
    )


def team_target(team: Team, since: date, target: str | None) -> None:
    TeamTargetVersion.objects.create(
        team_id=team.pk,
        effective_from=since,
        availability_target=target and Decimal(target),
    )


def by_name(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in answer["monitors"]}


# --- every figure of the set ----------------------------------------------------


def test_the_period_is_the_utc_month(november):
    assert november_report()["period"] == {
        "from": datetime(2026, 11, 1, tzinfo=UTC),
        "to": datetime(2026, 12, 1, tzinfo=UTC),
        "days": None,
        "month": "2026-11",
    }


def test_each_monitor_over_its_whole_period(november):
    m, erp, web = november["monitors"], november["erp"], november["web"]

    monitors = november_report()["monitors"]

    assert [each["name"] for each in monitors] == [
        "erp-api", "erp-batch", "intranet", "payroll", "shop",
    ]  # fmt: skip
    assert monitors == [
        {
            "id": m["erp-api"].pk,
            "name": "erp-api",
            "team": erp.pk,
            "deleted_at": None,
            "availability_ratio": float(Fraction(5520, 5760)),
            "availability_percent": "95.83",
            "judged_checks": 5760,
            "down_checks": 240,
            "invalid_checks": 0,
            "slow_percent": 2.17,  # 120 of 5,520
            "maintenance_percent": 0.0,
            "coverage_percent": 100.0,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "observed_minutes": 2880.0,
            "down_minutes": 120.0,
            "unobserved_minutes": 0.0,
            "checks": 5760,
            "checks_due": 5760,
            "completion_percent": 100.0,
            "p95_latency_ms": p95(48),  # 5,520 of 5,760 in it: 95.8%
            "top_errors": [
                {"error_type": "timeout", "checks": 200},
                {"error_type": "connection", "checks": 40},
            ],
            "incidents": {
                "availability": kind(
                    count=1,
                    recovered=1,
                    total_seconds=TWO_HOURS,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=TWO_HOURS,
                ),  # fmt: skip
                # 2 h of it in November; 4 h in the mean, resolved in November.
                "latency": kind(
                    count=1,
                    recovered=1,
                    total_seconds=TWO_HOURS,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=4 * 3600,
                ),  # fmt: skip
            },
            "targets": [],
        },
        {
            "id": m["erp-batch"].pk,
            "name": "erp-batch",
            "team": erp.pk,
            "deleted_at": None,
            "availability_ratio": 1.0,  # both down checks were in maintenance
            "availability_percent": "100.00",
            "judged_checks": 276,
            "down_checks": 0,
            "invalid_checks": 0,
            "slow_percent": 0.0,
            "maintenance_percent": 4.16,  # 1 of 24 hours
            "coverage_percent": 86.95,  # 20 of 23
            "coverage_required_percent": 90.0,
            "low_coverage": True,
            "observed_minutes": 1200.0,
            "down_minutes": 0.0,
            "unobserved_minutes": 180.0,
            "checks": 288,
            "checks_due": 288,
            "completion_percent": 100.0,
            "p95_latency_ms": p95(40),
            "top_errors": [],
            "incidents": {
                # Open at the month's end: 1 h in November, no time to resolve.
                "availability": kind(
                    count=1, open=1, total_seconds=3600, longest_seconds=3600
                ),  # fmt: skip
                "latency": NONE,
            },
            "targets": [],
        },
        {
            "id": m["intranet"].pk,
            "name": "intranet",
            "team": None,
            "deleted_at": None,
            "availability_ratio": None,
            "availability_percent": None,
            "judged_checks": 0,
            "down_checks": 0,
            "invalid_checks": 0,
            "slow_percent": None,
            "maintenance_percent": 100.0,
            "coverage_percent": None,
            "coverage_required_percent": None,
            "low_coverage": True,
            "observed_minutes": 0.0,
            "down_minutes": 0.0,
            "unobserved_minutes": 0.0,
            "checks": 288,
            "checks_due": 288,
            "completion_percent": 100.0,
            "p95_latency_ms": p95(40),
            "top_errors": [],
            "incidents": {"availability": NONE, "latency": NONE},
            "targets": [],
        },
        {
            "id": m["payroll"].pk,
            "name": "payroll",
            "team": web.pk,
            "deleted_at": None,
            "availability_ratio": float(Fraction(564, 576)),
            "availability_percent": "97.91",
            "judged_checks": 576,
            "down_checks": 12,
            "invalid_checks": 0,
            "slow_percent": 0.0,
            "maintenance_percent": 0.0,
            "coverage_percent": 100.0,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "observed_minutes": 2880.0,
            "down_minutes": 60.0,
            "unobserved_minutes": 0.0,
            "checks": 576,
            "checks_due": 576,
            "completion_percent": 100.0,
            "p95_latency_ms": p95(45),
            "top_errors": [{"error_type": "timeout", "checks": 12}],
            "incidents": {
                "availability": kind(
                    count=1,
                    recovered=1,
                    total_seconds=3600,
                    longest_seconds=3600,
                    mean_seconds_to_resolve=3600,
                ),  # fmt: skip
                "latency": kind(
                    count=1,
                    recovered=1,
                    total_seconds=3600,
                    longest_seconds=3600,
                    mean_seconds_to_resolve=3600,
                ),  # fmt: skip
            },
            "targets": [],
        },
        {
            "id": m["shop"].pk,
            "name": "shop",
            "team": web.pk,
            "deleted_at": at(2, 10),
            "availability_ratio": float(Fraction(384, 408)),
            "availability_percent": "94.11",
            "judged_checks": 408,
            "down_checks": 24,
            "invalid_checks": 0,
            "slow_percent": 0.0,
            "maintenance_percent": 0.0,
            "coverage_percent": 100.0,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "observed_minutes": 2040.0,
            "down_minutes": 120.0,
            "unobserved_minutes": 0.0,
            "checks": 408,
            "checks_due": 408,
            "completion_percent": 100.0,
            "p95_latency_ms": p95(50),
            "top_errors": [{"error_type": "wrong_status", "checks": 24}],
            "incidents": {
                "availability": kind(
                    count=1,
                    recovered=1,
                    total_seconds=TWO_HOURS,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=TWO_HOURS,
                ),  # fmt: skip
                # Ended by the deletion: in no time to resolve.
                "latency": kind(
                    count=1,
                    closed_by_deletion=1,
                    total_seconds=3600,
                    longest_seconds=3600,
                ),  # fmt: skip
            },
            "targets": [],
        },
    ]


def test_each_team_from_its_monitors_time_in_it(november):
    m, erp, web = november["monitors"], november["erp"], november["web"]
    erp_mean = (Fraction(5520, 5760) + 1 + Fraction(444, 456)) / 3

    teams = november_report()["teams"]

    assert teams == [
        {
            "id": erp.pk,
            "name": "ERP",
            # erp-api, erp-batch, and payroll's 38 hours in ERP (444 of 456 up).
            "monitors": 3,
            "availability_ratio": float(erp_mean),
            "availability_percent": "97.73",
            "worst_monitor": {
                "id": m["erp-api"].pk,
                "name": "erp-api",
                "availability_ratio": float(Fraction(5520, 5760)),
                "availability_percent": "95.83",
            },
            "slow_percent": 0.72,  # (120/5,520 + 0 + 0) / 3
            "maintenance_percent": 0.9,  # 1 of 110 monitor-hours
            "coverage_percent": 97.24,  # 106 of 109
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "incidents": {
                "availability": kind(
                    count=3,
                    open=1,
                    recovered=2,
                    total_seconds=TWO_HOURS + 3600 + 3600,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=5400,
                ),  # fmt: skip
                "latency": kind(
                    count=1,
                    recovered=1,
                    total_seconds=TWO_HOURS,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=4 * 3600,
                ),  # fmt: skip
            },
            "targets": [],
        },
        {
            "id": web.pk,
            "name": "Web",
            # shop, and payroll's 10 hours in Web.
            "monitors": 2,
            "availability_ratio": float((Fraction(384, 408) + 1) / 2),
            "availability_percent": "97.05",
            "worst_monitor": {
                "id": m["shop"].pk,
                "name": "shop",
                "availability_ratio": float(Fraction(384, 408)),
                "availability_percent": "94.11",
            },
            "slow_percent": 0.0,
            "maintenance_percent": 0.0,
            "coverage_percent": 100.0,
            "coverage_required_percent": 90.0,
            "low_coverage": False,
            "incidents": {
                "availability": kind(
                    count=1,
                    recovered=1,
                    total_seconds=TWO_HOURS,
                    longest_seconds=TWO_HOURS,
                    mean_seconds_to_resolve=TWO_HOURS,
                ),  # fmt: skip
                # payroll's opened a second after its move: Web's.
                "latency": kind(
                    count=2,
                    recovered=1,
                    closed_by_deletion=1,
                    total_seconds=7200,
                    longest_seconds=3600,
                    mean_seconds_to_resolve=3600,
                ),  # fmt: skip
            },
            "targets": [],
        },
    ]


def test_the_organization_as_the_mean_of_its_monitors(november):
    m = november["monitors"]
    ratios = [Fraction(5520, 5760), Fraction(1), Fraction(384, 408), Fraction(564, 576)]

    answer = november_report()

    assert answer["organization"] == {
        "monitors": 5,
        # intranet had no judged check: in no mean.
        "availability_ratio": float(sum(ratios) / 4),
        "availability_percent": "96.96",
        "worst_monitor": {
            "id": m["shop"].pk,
            "name": "shop",
            "availability_ratio": float(Fraction(384, 408)),
            "availability_percent": "94.11",
        },
        "slow_percent": 0.54,  # (120/5,520) / 4
        "maintenance_percent": 14.04,  # 25 of 178 monitor-hours
        "coverage_percent": 98.03,  # 150 of 153
        "coverage_required_percent": 90.0,
        "low_coverage": False,
        "incidents": {
            "availability": kind(
                count=4,
                open=1,
                recovered=3,
                total_seconds=TWO_HOURS + 3600 + TWO_HOURS + 3600,
                longest_seconds=TWO_HOURS,
                mean_seconds_to_resolve=6000,
            ),  # fmt: skip
            "latency": kind(
                count=3,
                recovered=2,
                closed_by_deletion=1,
                total_seconds=TWO_HOURS + 3600 + 3600,
                longest_seconds=TWO_HOURS,
                mean_seconds_to_resolve=9000,
            ),  # fmt: skip
        },
    }
    assert answer["monitors_without_team"] == 1


def test_the_notes_state_the_rules_then_how_many_have_low_coverage(november):
    notes = november_report()["notes"]

    assert notes[: len(NOTES)] == NOTES
    assert notes[len(NOTES) :] == [
        "Coverage is below what is required, or there was no time to observe, for "
        "0 of the teams and 2 of the monitors (`low_coverage`).",
        "1 of the monitors were in no team for some or all of the period: they "
        "count in the organization's figures only.",
    ]


@pytest.mark.parametrize("part", ["", "teams/", "monitors/"])
def test_each_answer_is_shaped_as_documented(november, api, monkeypatch, part):
    monkeypatch.setattr(services, "timezone", SimpleNamespace(now=lambda: NOW))
    team_target(november["erp"], NOV_1, "99")
    monitor_target(november["monitors"]["erp-api"], NOV_1, "99")

    answer = api.get(f"/reliability/{part}?month=2026-11")

    assert answer.status_code == 200
    assert shape(answer.json()) == documented(
        generate(), "get", f"/t/{{slug}}/reliability/{part}", "200"
    )


# --- one team, or none ------------------------------------------------------------


def test_a_teams_report_holds_its_part_only(november):
    m, erp = november["monitors"], november["erp"]

    answer = november_report(team=erp.pk)

    assert [each["id"] for each in answer["teams"]] == [erp.pk]
    assert answer["organization"] == {
        **{
            k: v
            for k, v in answer["teams"][0].items()
            if k not in ("id", "name", "targets")
        }
    }
    payroll = by_name(answer)["payroll"]
    assert (payroll["team"], payroll["judged_checks"], payroll["down_checks"]) == (
        erp.pk,
        456,
        12,
    )
    assert payroll["incidents"]["latency"] == NONE, "opened in Web"
    assert set(by_name(answer)) == {"erp-api", "erp-batch", "payroll"}
    assert answer["monitors_without_team"] == 0
    assert m["shop"].pk not in [each["id"] for each in answer["monitors"]]


def test_the_part_in_no_team(november):
    answer = whole_report(month="2026-11", team="none", now=NOW)

    assert set(by_name(answer)) == {"intranet"}
    assert answer["teams"] == []
    assert answer["monitors_without_team"] == 1
    assert by_name(answer)["intranet"]["team"] is None


# --- the past stays put -----------------------------------------------------------


def test_a_team_deleted_since_keeps_its_part_without_a_name(november):
    erp = november["erp"]
    for monitor in Monitor.objects.filter(team=erp):
        moved(monitor, None, NOW - timedelta(days=1))
    Team.objects.filter(pk=erp.pk).delete()

    answer = november_report()

    (gone,) = [each for each in answer["teams"] if each["id"] == erp.pk]
    assert gone["name"] is None
    assert gone["monitors"] == 3
    assert by_name(answer)["erp-api"]["team"] == erp.pk
    assert answer["organization"]["monitors"] == 5
    with pytest.raises(UnknownTeam):
        november_report(team=erp.pk)


def test_deleting_a_monitor_later_changes_none_of_the_periods_figures(november):
    before = november_report()

    Monitor.all_objects.filter(pk=november["monitors"]["erp-api"].pk).update(
        deleted_at=NOW, purge_after=NOW + timedelta(days=7)
    )

    after = november_report()
    assert after["organization"] == before["organization"]
    assert after["teams"] == before["teams"]
    assert by_name(after)["erp-api"]["deleted_at"] == NOW


def purged_by_hand(monitor: Monitor) -> None:
    """What the purge keeps of a monitor, written as it writes it, and the monitor
    gone with its incidents (docs/adr/0059)."""
    gone = Monitor.all_objects.get(pk=monitor.pk)
    summaries = []
    for each in Incident.objects.filter(monitor_id=gone.pk):
        assert each.resolved_at is not None and each.ending is not None
        summaries.append(
            IncidentSummary(
                id=each.pk,
                monitor_id=each.monitor_id,
                kind=each.kind,
                opened_at=each.opened_at,
                resolved_at=each.resolved_at,
                closed_reason=each.ending,
            )
        )
    IncidentSummary.objects.bulk_create(summaries)
    assert gone.deleted_at is not None and gone.purge_after is not None
    PurgedMonitor.objects.create(
        id=gone.pk,
        team_id=gone.team_id,
        deleted_at=gone.deleted_at,
        purge_after=gone.purge_after,
        purged_at=NOW,
    )
    gone.delete()


def by_id(answer: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {each["id"]: each for each in answer["monitors"]}


def without_name(answer: dict[str, Any], monitor: Monitor) -> dict[str, Any]:
    """The answer with the monitor's name taken out wherever it is shown, and
    without the notes."""

    def unnamed(each: dict[str, Any]) -> dict[str, Any]:
        worst = each["worst_monitor"]
        if worst and worst["id"] == monitor.pk:
            return {**each, "worst_monitor": {**worst, "name": None}}
        return each

    return {
        **answer,
        "notes": None,
        "organization": unnamed(answer["organization"]),
        "teams": [unnamed(each) for each in answer["teams"]],
        "monitors": {
            pk: {**each, "name": None} if pk == monitor.pk else each
            for pk, each in by_id(answer).items()
        },
    }


@pytest.mark.parametrize("team", [None, "web"])
def test_a_purged_monitor_keeps_its_figures_and_incidents_but_not_its_name(
    november, team
):
    shop = november["monitors"]["shop"]
    team_id = november[team].pk if team else None
    before = november_report(team=team_id)

    purged_by_hand(shop)

    after = november_report(team=team_id)
    assert not Monitor.all_objects.filter(pk=shop.pk).exists()
    assert without_name(after, shop) == without_name(before, shop)
    assert by_id(after)[shop.pk]["name"] is None
    assert by_id(after)[shop.pk]["deleted_at"] == at(2, 10)
    assert after["notes"] == [*before["notes"], PURGED_NOTE]


def test_moving_a_monitor_later_changes_neither_teams_past(november):
    erp, web = november["erp"], november["web"]
    before = {team: november_report(team=team.pk) for team in (erp, web)}

    moved(november["monitors"]["erp-api"], web.pk, NOW - timedelta(days=2))

    assert {team: november_report(team=team.pk) for team in (erp, web)} == before


def test_a_month_read_from_stored_days_only_equals_it_computed_from_its_hours(
    monkeypatch,
):
    """August is over 91 days back: its hourly rows would be gone. Computed while
    they exist, then stored and the checks and hours deleted: the same answer."""
    monitor = alive_from(
        create_monitor(name="erp-api", interval_s=60),
        datetime(2026, 8, 1, tzinfo=UTC),
    )
    august_3 = datetime(2026, 8, 3, tzinfo=UTC)
    checks_every_minute(
        monitor, range(24), day=(august_3 - datetime(2026, 11, 3, tzinfo=UTC)).days
    )
    Check.objects.filter(
        monitor=monitor, checked_at__lt=august_3 + timedelta(hours=1)
    ).update(outcome="down", status_code=500, error_type="wrong_status")
    retention.roll_up(NOW)
    monkeypatch.setattr(report_sums, "LIVE_DAYS", 31)
    computed = whole_report(month="2026-08", now=NOW)

    assert daily.roll_up_days(NOW) == 31
    Check.objects.all().delete()
    CheckHour.objects.all().delete()

    assert whole_report(month="2026-08", now=NOW) == computed
    (figures,) = computed["monitors"]
    assert (figures["judged_checks"], figures["down_checks"]) == (1440, 60)
    # 30 days, less the creation's grace and the last check's.
    assert figures["unobserved_minutes"] == 30 * 1440 - 0.33


# --- display -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("up", "of", "shown"),
    [
        (9_999, 10_000, "99.99"),
        (99_999, 100_000, "99.99+"),
        (9_999_999, 10_000_000, "99.99+"),
        (10_000, 10_000, "100.00"),
        (9_962, 10_000, "99.62"),
        (2, 3, "66.66"),
    ],
)
def test_availability_is_floored_and_never_shows_100_with_a_down_check(up, of, shown):
    assert percent_text(Fraction(up, of)) == shown


def test_a_ratio_beyond_a_doubles_precision_still_says_99_99_plus(november):
    ratio = Fraction(10**17 - 1, 10**17)

    assert float(ratio) == 1.0
    assert percent_text(ratio) == "99.99+"


def test_coverage_below_the_setting_flags_the_monitor_its_team_and_the_organization(
    settings,
):
    settings.PULSE_LOW_COVERAGE_PERCENT = 90
    erp = create_team("ERP")
    monitor = create_monitor(name="erp-api", team=erp)
    day_row(monitor, NOV_1, erp, checks=1000, eligible_h=20, judged_h=17)
    all_rolled_until(date(2026, 12, 9))

    answer = november_report()

    assert answer["monitors"][0]["coverage_percent"] == 85.0
    assert answer["monitors"][0]["low_coverage"] is True
    assert answer["teams"][0]["low_coverage"] is True
    assert answer["organization"]["low_coverage"] is True
    assert answer["notes"][len(NOTES) :] == [
        "The organization: coverage is below the 90% required for this period.",
        "Coverage is below what is required, or there was no time to observe, for "
        "1 of the teams and 1 of the monitors (`low_coverage`).",
    ]


def test_an_incident_still_open_counts_to_now():
    monitor = create_monitor()
    incident(monitor, "availability", NOW - timedelta(hours=3), None)

    answer = whole_report(days=7, now=NOW)

    assert answer["organization"]["incidents"]["availability"] == kind(
        count=1, open=1, total_seconds=3 * 3600, longest_seconds=3 * 3600
    )


def test_an_organization_without_monitors_answers_nulls_and_zeros():
    answer = whole_report(days=30, now=NOW)

    assert answer["organization"] == {
        "monitors": 0,
        "availability_ratio": None,
        "availability_percent": None,
        "worst_monitor": None,
        "slow_percent": None,
        "maintenance_percent": None,
        "coverage_percent": None,
        "coverage_required_percent": None,
        "low_coverage": True,
        "incidents": {"availability": NONE, "latency": NONE},
    }
    assert (answer["teams"], answer["monitors"], answer["monitors_without_team"]) == (
        [],
        [],
        0,
    )


# --- the period ---------------------------------------------------------------------


@pytest.mark.parametrize("days", [7, 30, 90])
def test_days_are_whole_utc_days_up_to_now(days):
    answer = whole_report(days=days, now=NOW)

    assert answer["period"] == {
        "from": datetime(2026, 12, 10, tzinfo=UTC) - timedelta(days=days - 1),
        "to": NOW,
        "days": days,
        "month": None,
    }


def test_the_current_month_runs_to_now():
    assert whole_report(month="2026-12", now=NOW)["period"] == {
        "from": datetime(2026, 12, 1, tzinfo=UTC),
        "to": NOW,
        "days": None,
        "month": "2026-12",
    }


@pytest.mark.parametrize("month", ["2025-11", "2027-01", "11-2026", "2026-13", ""])
def test_a_month_outside_the_last_twelve_is_refused(month):
    with pytest.raises(InvalidInputError) as refused:
        whole_report(month=month, now=NOW)

    assert (refused.value.field, refused.value.messages) == (
        "month",
        ["Give a month from 2025-12 to 2026-12, as YYYY-MM."],
    )


def test_a_month_older_than_the_figures_kept_is_refused(settings):
    settings.PULSE_DAILY_ROLLUP_DAYS = 120

    with pytest.raises(InvalidInputError) as refused:
        whole_report(month="2026-08", now=NOW)

    assert refused.value.messages == [
        "Figures are kept 120 days: give a month from 2026-09 to 2026-12."
    ]
    assert whole_report(month="2026-09", now=NOW)["period"]["month"]


# --- what it costs --------------------------------------------------------------------


@pytest.mark.parametrize("how_many", [1, 50])
def test_the_queries_do_not_grow_with_monitors_or_their_targets(how_many, monkeypatch):
    """Stored days and computed ones in one period."""
    # A slow machine would compute them again in a place, which has its own queries.
    monkeypatch.setattr(report_time, "FREE_S", 60)
    monkeypatch.setattr(report_time, "FREE_PER_WINDOW_MS", 10**6)
    erp = create_team("ERP")
    for n in range(how_many):
        monitor = alive_from(
            create_monitor(name=f"m{n}", team=erp), datetime(2026, 12, 1, tzinfo=UTC)
        )
        for day in range(1, 11):
            monitor_target(monitor, date(2026, 12, day), f"9{day % 10}")
        day_row(monitor, date(2026, 12, 5), erp, checks=10, latency_buckets={"48": 10},
                error_counts={"timeout": 1})  # fmt: skip
        incident(monitor, "availability", NOW - timedelta(hours=1), None)
    for day in range(1, 11):
        team_target(erp, date(2026, 12, day), f"9{day % 10}")
    all_rolled_until(date(2026, 12, 8))

    def queries(read: Callable[..., Any]) -> int:
        with CaptureQueriesContext(connection) as made:
            read(days=7, team=erp.pk, now=NOW)
        return len(made)

    assert queries(services.get_reliability) == 11
    assert queries(partial(services.reliability_of_teams, 40, 0)) == 15
    assert queries(partial(services.reliability_of_monitors, 40, 0)) == 16


# --- a monitor's team, and incidents, at the edges of a move ---------------------------


def test_a_move_in_the_last_hour_leaves_the_monitor_in_the_team_its_rows_are_in():
    """Hours go to the team at the hour's start: moved at 23:30 on the month's last
    day, all of November is ERP's, and so is the monitor's team in the answer."""
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(create_monitor(name="erp-api", team=erp), OCTOBER)
    moved(monitor, web.pk, at(30, 23, 30))
    day_row(monitor, date(2026, 11, 30), erp, checks=288)
    all_rolled_until(date(2026, 12, 9))

    answer = november_report()

    assert answer["monitors"][0]["team"] == erp.pk
    assert [each["id"] for each in answer["teams"]] == [erp.pk]


def test_an_incident_opened_in_a_team_the_monitor_left_still_counts_for_it():
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(create_monitor(name="erp-api", team=erp), OCTOBER)
    incident(monitor, "availability", datetime(2026, 12, 1, tzinfo=UTC), None)
    moved(monitor, web.pk, datetime(2026, 12, 2, tzinfo=UTC))
    for day in range(4, 10):
        day_row(monitor, date(2026, 12, day), web, checks=288)
    all_rolled_until(date(2026, 12, 9))
    still_open = kind(count=1, open=1, total_seconds=7 * 86400 - 12 * 3600,
                      longest_seconds=7 * 86400 - 12 * 3600)  # fmt: skip

    whole = whole_report(days=7, now=NOW)
    erps = whole_report(days=7, team=erp.pk, now=NOW)

    (left,) = [each for each in whole["teams"] if each["id"] == erp.pk]
    assert (left["monitors"], left["availability_ratio"]) == (0, None)
    assert left["incidents"]["availability"] == still_open
    assert erps["monitors"] == []
    assert erps["organization"] == {
        k: v for k, v in erps["teams"][0].items() if k not in ("id", "name", "targets")
    }
    assert erps["organization"]["incidents"]["availability"] == still_open


def test_an_incident_is_opened_on_the_database_clock_whatever_the_workers(
    monkeypatch,
):
    """A worker whose clock is a minute behind the database's opens an incident right
    after a move: it still goes to the team the monitor was moved to."""
    erp, web = create_team("ERP"), create_team("Web")
    monitor = create_monitor(name="erp-api", team=erp)
    Monitor.objects.filter(pk=monitor.pk).update(team=web)
    behind = timezone.now() - timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: behind)

    opened = incident_rules.open_incident_for(monitor, kind="availability")

    moved_at = MonitorTeamPeriod.objects.get(monitor_id=monitor.pk, team_id=web.pk)
    assert opened.opened_at >= moved_at.since
    answer = whole_report(days=7, team=web.pk, now=database_clock())
    assert answer["organization"]["incidents"]["availability"]["count"] == 1


ALTERNATING = """
INSERT INTO monitor_team_periods (monitor_id, team_id, since, until)
SELECT %(monitor)s, CASE WHEN i %% 2 = 0 THEN %(one)s ELSE %(other)s END,
       %(first)s::timestamptz + i * interval '1 second',
       CASE WHEN i < %(moves)s - 1
            THEN %(first)s::timestamptz + (i + 1) * interval '1 second' END
FROM generate_series(0, %(moves)s - 1) AS i
"""


@pytest.mark.parametrize("moves", [10, 20_000])
def test_the_report_reads_as_little_however_often_a_monitor_changed_teams(moves):
    """Over a stored day and a computed one, with incidents opened in the middle of the
    moves: neither the report's time nor its memory follows them."""
    erp, web = create_team("ERP"), create_team("Web")
    monitor = alive_from(create_monitor(name="erp-api", team=erp), OCTOBER)
    MonitorTeamPeriod.objects.all().delete()
    first = datetime(2026, 12, 8, 1, tzinfo=UTC)
    with connection.cursor() as cursor:
        cursor.execute(
            ALTERNATING,
            {
                "monitor": monitor.pk,
                "one": erp.pk,
                "other": web.pk,
                "first": first,
                "moves": moves,
            },
        )
        cursor.execute("ANALYZE monitor_team_periods")
    day_row(monitor, date(2026, 12, 8), erp, checks=144)
    day_row(monitor, date(2026, 12, 8), web, checks=144)
    all_rolled_until(date(2026, 12, 8))
    for minutes in range(10):
        opened = first + timedelta(minutes=minutes)
        incident(monitor, "latency", opened, opened + timedelta(days=1))

    with CaptureQueriesContext(connection) as queries:
        answer = whole_report(days=7, now=NOW)
        whole_report(days=7, team=erp.pk, now=NOW)

    assert answer["monitors"][0]["team"] == web.pk
    touched = 0
    for query in queries:
        if "monitor_team_periods" in query["sql"]:
            with connection.cursor() as cursor:
                cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query['sql']}")
                (([plan],),) = cursor.fetchall()
            touched += team_periods_read(plan["Plan"])
    assert 0 < touched < 8_000


def team_periods_read(node: dict[str, Any]) -> int:
    here = 0
    if node.get("Relation Name") == "monitor_team_periods":
        rows = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
        here = int(rows * node["Actual Loops"])
    return here + sum(map(team_periods_read, node.get("Plans", [])))


some_team = st.sampled_from([None, 1, 2, 3])


@hypothesis_settings(max_examples=60, deadline=None)
@given(
    history=st.lists(st.tuples(some_team, st.integers(0, 5)), min_size=1, max_size=8),
    had=st.sets(some_team, min_size=1),
    deleted=st.none() | st.integers(1, 45),
    opened=st.integers(0, 45),
)
def test_the_last_team_and_an_incidents_team_whatever_the_moves(
    history, had, deleted, opened
):
    """The same as looking through every period, newest first. Two moves at one moment
    count in the order they were made."""
    MonitorTeamPeriod.objects.all().delete()
    Incident.objects.all().delete()
    Monitor.objects.all().delete()
    monitor = create_monitor()
    MonitorTeamPeriod.objects.all().delete()
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    periods, hour = [], 2
    for team, hours in history:
        periods.append((team, start + timedelta(hours=hour)))
        hour += hours
    for n, (team, since) in enumerate(periods):
        until = periods[n + 1][1] if n + 1 < len(periods) else None
        MonitorTeamPeriod.objects.create(
            monitor_id=monitor.pk, team_id=team, since=since, until=until
        )
    gone = None if deleted is None else start + timedelta(hours=deleted)
    if gone:
        deleted_at(monitor, gone)
    opened_at = start + timedelta(hours=opened)
    incident(monitor, "latency", opened_at, None)
    CheckDay.objects.all().delete()
    for team in had:
        stored_day(monitor.pk, start.date(), team_id=team, eligible_h=1)

    day = start.date(), start.date(), start
    _, (listed,) = Sums(*day, end, None, NOW).monitors(limit=1, offset=0)

    before = min(end, gone or end)
    found = [team for team, since in reversed(periods) if since < before]
    in_rows = [team for team in found if team in had]
    fallback = min(had, key=lambda team: (team is None, team))
    assert listed["team"] == (in_rows[0] if in_rows else fallback)
    sums = Sums(*day, NOW, None, NOW)
    then = [team for team, since in periods if since <= opened_at]
    assert list(sums.incidents("team_id", sums.of)) == [
        then[-1] if then else periods[0][0]
    ]


# --- days not stored yet ----------------------------------------------------------------


def lagging(stored_until: date) -> Monitor:
    monitor = alive_from(create_monitor(name="erp-api"), OCTOBER)
    all_rolled_until(stored_until)
    return monitor


def test_days_nobody_was_monitored_in_are_not_waited_for():
    """The only monitor, deleted for forty days and restored this morning."""
    monitor = alive_from(create_monitor(name="erp-api"), OCTOBER)
    deleted_at(monitor, NOW - timedelta(days=40))
    all_rolled_until((NOW - timedelta(days=40)).date())
    restored_at(monitor, NOW - timedelta(hours=2))

    report = whole_report(days=7, now=NOW)

    assert report["organization"]["monitors"] == 1


@pytest.mark.parametrize(
    ("stored_until", "refused"),
    [(date(2026, 12, 9), False), (date(2026, 12, 7), False), (date(2026, 12, 6), True)],
)
def test_up_to_three_days_not_stored_yet_are_computed_more_are_a_503(
    stored_until, refused
):
    lagging(stored_until)

    if refused:
        with pytest.raises(DaysNotStoredYet) as raised:
            whole_report(days=7, now=NOW)
        assert raised.value.retry_after == 900
    else:
        answer = whole_report(days=7, now=NOW)
        assert answer["monitors"][0]["name"] == "erp-api"


def test_a_month_fully_stored_answers_while_later_days_are_not():
    lagging(date(2026, 12, 6))

    assert whole_report(month="2026-11", now=NOW)["period"]["month"]


def test_days_before_the_first_monitor_cost_nothing_and_are_never_refused():
    """A new organization has no day stored yet: only its monitors' days count."""
    alive_from(create_monitor(name="erp-api"), NOW - timedelta(hours=30))

    answer = whole_report(days=90, now=NOW)

    assert answer["monitors"][0]["name"] == "erp-api"


# --- targets and error budgets (docs/adr/0060) -----------------------------------------


def a_month_at_99_95(hours_covered_per_day: list[int]) -> Monitor:
    """One monitor in November: 2,400 checks a day at 36 s, 72,000 in all, 36 of
    them down on the first day."""
    monitor = create_monitor(name="erp-api", interval_s=36)
    monitor_target(monitor, OCTOBER.date(), "99.9")
    for n, covered in enumerate(hours_covered_per_day):
        day_row(monitor, NOV_1 + timedelta(days=n), checks=2400,
                failures=36 if n == 0 else 0, judged_h=covered)  # fmt: skip
    all_rolled_until(date(2026, 12, 9))
    return monitor


def test_a_target_met_with_half_its_budget_used():
    a_month_at_99_95([24] * 30)

    (monitor,) = november_report()["monitors"]

    assert monitor["availability_ratio"] == 0.9995
    (target,) = monitor["targets"]
    assert target == {
        "from": NOV_1,
        "to": date(2026, 11, 30),
        "availability_ratio": 0.9995,
        "availability_percent": "99.95",
        "coverage_percent": 100.0,
        "coverage_required_percent": 90.0,
        "low_coverage": False,
        "availability_target": "99.900",
        "met": True,
        "reason": None,
        "budget_used_percent": 50.0,
        "budget_percent_left": 50.0,
        "budget_minutes": 43.2,
        "down_minutes": 21.6,
        "unobserved_minutes": 0,
    }


def test_the_same_month_at_85_percent_coverage_has_no_verdict(settings):
    settings.PULSE_LOW_COVERAGE_PERCENT = 90
    a_month_at_99_95([24] * 18 + [15] * 12)

    (monitor,) = november_report()["monitors"]

    assert monitor["coverage_percent"] == 85.0
    (target,) = monitor["targets"]
    assert target == {
        "from": NOV_1,
        "to": date(2026, 11, 30),
        "availability_ratio": 0.9994117647058823,
        "availability_percent": "99.94",
        "coverage_percent": 85.0,
        "coverage_required_percent": 90.0,
        "low_coverage": True,
        "availability_target": "99.900",
        "met": None,
        "reason": "insufficient_coverage",
        # The same 21.6 minutes down, of fewer observed ones.
        "budget_used_percent": 58.83,
        "budget_percent_left": 41.17,
        "budget_minutes": 36.72,
        "down_minutes": 21.6,
        "unobserved_minutes": 6480,
    }


def test_a_teams_target_judges_its_mean_and_each_monitor_only_its_own(november):
    """erp-batch was observed for 20 of its 23 hours: enough once 80% is."""
    CheckDay.objects.update(coverage_line=80)
    erp = november["erp"]
    team_target(erp, NOV_1, "99")
    erp_mean = (Fraction(5520, 5760) + 1 + Fraction(444, 456)) / 3

    answer = november_report()

    teams = {each["name"]: each for each in answer["teams"]}
    (target,) = teams["ERP"]["targets"]
    judged = judge_team(erp_mean, Decimal("99"), low=False, estimated=False)
    assert judged.items() <= target.items()
    assert judged == {
        "availability_target": "99.000",
        "met": False,
        "reason": None,
        "budget_used_percent": 226.61,
        "budget_percent_left": -126.61,
    }
    assert teams["Web"]["targets"] == []
    assert all(each["targets"] == [] for each in answer["monitors"])
    assert "targets" not in answer["organization"]


def test_a_monitor_moved_between_teams_is_judged_on_its_part_in_the_team_asked(
    november,
):
    m, web = november["monitors"], november["web"]
    monitor_target(m["payroll"], NOV_1, "99.9")

    (whole,) = by_name(november_report())["payroll"]["targets"]
    (in_web,) = by_name(november_report(team=web.pk))["payroll"]["targets"]

    # 564 of 576 up in all; 120 of 120 in Web.
    judged = judge_monitor(
        Time(
            eligible_ms=48 * HOUR_MS,
            judged_ms=48 * HOUR_MS,
            down_ms=48 * HOUR_MS * 12 // 576,
        ),
        Decimal("99.9"),
        low=False,
        estimated=False,
    )
    assert judged.items() <= whole.items()
    assert whole["met"] is False
    assert in_web["met"] is True
    assert in_web["budget_minutes"] == 0.6


def test_a_target_changes_only_the_targets_of_its_monitor_or_team(november):
    m, erp = november["monitors"], november["erp"]
    before = november_report()

    team_target(erp, NOV_1, "95")
    monitor_target(m["erp-api"], NOV_1, "90")
    after = november_report()

    def without_targets(answer: dict[str, Any]) -> dict[str, Any]:
        return {
            **answer,
            "teams": [{**each, "targets": []} for each in answer["teams"]],
            "monitors": [{**each, "targets": []} for each in answer["monitors"]],
        }

    assert without_targets(after) == before
    assert by_name(after)["erp-api"]["targets"][0]["met"] is True
