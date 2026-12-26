"""The reliability report's SQL gives what a plain calculation gives, on random
histories that often lie exactly on an edge."""

import random
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from monitors import reliability
from monitors.models import (
    DAY_MS,
    Check,
    CheckDay,
    Incident,
    IncidentClosedReason,
    IncidentKind,
    Monitor,
    MonitorTargetVersion,
)
from teams.models import Team, TeamTargetVersion
from tests.conftest import create_monitor, create_team
from tests.monitors.plain_sums import PlainSums
from tests.monitors.test_daily_figures import alive_from, deleted_at, moved
from tests.monitors.test_reliability import NOW, OCTOBER, at, purged_by_hand
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
MONTH_ENDS = [at(1, 0), at(30, 0) + DAY]
# What a target or a coverage is often exactly equal to.
LINES = [90, 95, 99]


def stored(r: random.Random, monitor_id: int, team: Team | None, back: int) -> CheckDay:
    line = r.choice(LINES)
    judged = r.choice(
        [DAY_MS, DAY_MS * line // 100, DAY_MS * line // 100 - 1, DAY_MS // 2, 0]
    )
    down = r.choice([0, 0, judged // 100, judged // 20, judged // 15, judged // 3])
    checks = r.randint(0, 1440) if judged else 0
    return CheckDay(
        monitor_id=monitor_id,
        team_id=team.pk if team else None,
        day=NOW.date() - back * DAY,
        eligible_ms=0 if judged == 0 and r.random() < 0.5 else DAY_MS,
        maintenance_ms=0,
        judged_ms=judged,
        down_ms=down,
        degraded_ms=r.choice([0, (judged - down) // 3]),
        checks_due=1440,
        checks=checks,
        failures=checks // 5,
        degraded=0,
        maintenance_checks=checks // 9,
        maintenance_failures=checks // 50,
        maintenance_degraded=0,
        invalid_checks=r.randint(0, 3),
        time_estimated=r.random() < 0.02,
        coverage_line=line,
        latency_buckets={str(r.randint(1, 90)): r.randint(1, 99) for _ in range(3)},
        error_counts={r.choice(["timeout", "dns", "tls", "connection"]): 2},
    )


def add_incidents(r: random.Random, monitor: Monitor) -> None:
    for kind in IncidentKind.values:
        for n in range(r.randint(0, 3)):
            opened = r.choice([*MONTH_ENDS, NOW - r.random() * 60 * DAY])
            ended = r.choice([*MONTH_ENDS, NOW, opened + r.random() * 9 * DAY])
            resolved = None if n == 0 and r.random() < 0.3 else max(opened, ended)
            Incident.objects.create(
                monitor=monitor,
                kind=kind,
                opened_at=opened,
                resolved_at=resolved,
                closed_reason=r.choice([None, *IncidentClosedReason])
                if resolved
                else None,
            )


def a_history(r: random.Random) -> list[Team]:
    teams = [create_team(name) for name in r.sample(["ERP", "Web", "app", "É"], 3)]
    monitors = [
        alive_from(create_monitor(name=name, team=r.choice([None, *teams])), OCTOBER)
        for name in r.sample(["shop", "Shop", "api", "API", "é", "z-9", "z_9", "10"], 6)
    ]
    days = []
    for monitor in monitors:
        team = monitor.team
        for back in range(3, r.choice([5, 40, 65])):
            if r.random() < 0.05:
                team = r.choice([None, *teams])
            if r.random() < 0.95:
                days.append(stored(r, monitor.pk, team, back))
    CheckDay.objects.bulk_create(days)
    # Every day up to this one is stored, so the last three are computed.
    nobody = stored(r, 999_999, None, 3)
    nobody.eligible_ms = nobody.judged_ms = nobody.down_ms = nobody.degraded_ms = 0
    nobody.save()
    for monitor in monitors:
        now_in = monitor.team_id
        # Often all within the computed days, and off the hour.
        apart = r.choice([0.7, 17]) * timedelta(hours=1)
        for back in sorted(r.sample(range(1, 90), r.randint(0, 3)), reverse=True):
            now_in = r.choice(
                [t for t in [None, *(t.pk for t in teams)] if t != now_in]
            )
            moved(monitor, now_in, NOW - back * apart)
        add_incidents(r, monitor)
        Check.objects.bulk_create(
            Check(
                monitor=monitor,
                checked_at=NOW - timedelta(hours=30) + timedelta(minutes=n),
                outcome=r.choice(["up", "up", "down", "degraded", "invalid"]),
                latency_ms=r.randint(5, 900),
                error_type="timeout",
            )
            for n in range(r.randint(0, 50))
        )
    for owners, versions, key in (
        (monitors, MonitorTargetVersion, "monitor_id"),
        (teams, TeamTargetVersion, "team_id"),
    ):
        for owner in owners:
            for back in r.sample(range(70), r.randint(0, 6)):
                target = r.choice(["90", "95", "99", "96.667", None])
                versions.objects.create(
                    **{key: owner.pk},
                    effective_from=NOW.date() - back * DAY,
                    availability_target=target and Decimal(target),
                )
    for monitor in r.sample(monitors, 3):
        Incident.objects.filter(monitor=monitor, resolved_at=None).update(
            resolved_at=NOW
        )
        deleted_at(monitor, NOW - r.random() * 50 * DAY)
        if r.random() < 0.5:
            purged_by_hand(monitor)
    return teams


@pytest.mark.parametrize("seed", range(12))
def test_the_sums_are_those_of_a_plain_calculation(seed, monkeypatch):
    r = random.Random(seed)
    teams = a_history(r)

    for period in ({"days": 7}, {"days": 90}, {"month": "2026-11"}):
        for team in (None, "none", r.choice(teams).pk):
            asked: dict[str, Any] = {**period, "team": team, "now": NOW}
            found = whole_report(**asked, limit=4)
            with monkeypatch.context() as plain:
                plain.setattr(reliability, "Sums", PlainSums)
                assert found == whole_report(**asked)
