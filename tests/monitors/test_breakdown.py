"""GET /t/<slug>/monitors/<id>/breakdown/: a monitor's checks by outcome, status class
and code, and cause, read like uptime: from the raw checks inside their 7 days, from
the hourly rows and the newest raw checks beyond (docs/adr/0038). Every expected
number below is worked out by hand from the checks listed in `month_of_checks`."""

import random
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from core import outbound
from monitors import breakdown, retention, services
from monitors.models import Check, CheckHour, Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    FakeTransport,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db


@pytest.fixture
def monitor(monitor: Monitor) -> Monitor:
    """Monitored since before every window here."""
    return alive_from(monitor, datetime(2026, 8, 1, tzinfo=UTC))


# Thursday 3 December 2026, 12:30 UTC: "now" for the hand-computed windows.
NOW = datetime(2026, 12, 3, 12, 30, tzinfo=UTC)
NO_CLASS = {"1xx": 0, "2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0}
NO_CHECK = {
    "checks": 0,
    "outcomes": {"up": 0, "degraded": 0, "down": 0, "invalid": 0},
    "status_classes": NO_CLASS,
    "p95_latency_ms": {"passing": None},
    "coverage_percent": 0.0,
    "unobserved_minutes": 1440.0,
}
# A window's first day starts at 12:00, its last ends at 12:30.
NO_CHECK_FROM_NOON = NO_CHECK | {"unobserved_minutes": 720.0}
NO_ERRORS = {
    "timeout": 0,
    "connection_refused": 0,
    "dns": 0,
    "wrong_status": 0,
    "assertion_failed": 0,
    "blocked": 0,
    "tls": 0,
    "error": 0,
}


def at(day: int, month: int, hour: int, minute: int) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def middle_of_bucket(latency_ms: int) -> int:
    """What the hourly latency buckets say for a latency: the middle of its bucket,
    1.1 ** (b + 0.5) for the bucket b holding 1.1 ** b to 1.1 ** (b + 1) ms."""
    bucket = 0
    while 1.1 ** (bucket + 1) <= latency_ms:
        bucket += 1
    return round(float(1.1 ** (bucket + 0.5)))


def classes(**counts: int) -> dict[str, int]:
    return {**NO_CLASS, **counts}


def errors(**counts: int) -> dict[str, int]:
    return {**NO_ERRORS, **counts}


def add(
    monitor: Monitor,
    checked_at: datetime,
    outcome: str,
    status_code: int | None,
    latency_ms: int,
    error_type: str | None = None,
    *,
    maintenance: bool = False,
) -> None:
    Check.objects.create(
        monitor=monitor,
        checked_at=checked_at,
        outcome=outcome,
        status_code=status_code,
        latency_ms=latency_ms,
        error_type=error_type,
        during_maintenance=maintenance,
    )


@pytest.fixture(autouse=True)
def a_week_of_raw_checks(settings):
    settings.PULSE_RAW_CHECK_DAYS = 7


@pytest.fixture
def month_of_checks(monitor: Monitor) -> Monitor:
    """Fifteen checks in four hours, a minute apart at an interval of 30 s: each stands
    for 40 s. Then the hourly job as of NOW: the first two
    hours are left as hourly rows only, the third is in both (read from its row over
    30 and 90 days, from its checks over 7), the fourth is not summed up yet."""
    # 24 October, 40 days back: in the 90-day window only.
    add(monitor, at(24, 10, 13, 5), "up", 200, 100)
    add(monitor, at(24, 10, 13, 6), "down", 999, 50, "wrong_status")
    # 23 November, 10 days back.
    add(monitor, at(23, 11, 8, 1), "down", 503, 300, "wrong_status", maintenance=True)
    add(monitor, at(23, 11, 8, 2), "down", 503, 300, "wrong_status")
    add(monitor, at(23, 11, 8, 3), "down", None, 5000, "timeout")
    add(monitor, at(23, 11, 8, 4), "up", 200, 120)
    # 1 December, 2 days back.
    add(monitor, at(1, 12, 10, 1), "up", 200, 100)
    add(monitor, at(1, 12, 10, 2), "up", 200, 100)
    add(monitor, at(1, 12, 10, 3), "up", 200, 100)
    add(monitor, at(1, 12, 10, 4), "degraded", 200, 900)
    add(monitor, at(1, 12, 10, 5), "up", 301, 80, maintenance=True)
    add(monitor, at(1, 12, 10, 6), "down", None, 10, "dns")
    add(monitor, at(1, 12, 10, 7), "down", 520, 200, "wrong_status")
    # 3 December, 10 minutes before NOW.
    add(monitor, at(3, 12, 12, 20), "up", 200, 160)
    add(monitor, at(3, 12, 12, 21), "down", None, 1, "blocked")

    retention.roll_up(NOW)
    retention.prune(NOW)
    assert Check.objects.count() == 9  # 1 and 3 December
    return monitor


def read(monitor: Monitor, days: int, per_day: bool = False) -> dict[str, Any]:
    return services.get_breakdown(monitor, days, per_day=per_day, now=NOW)


def days_of(answer: dict[str, Any]) -> dict[date, dict[str, Any]]:
    return {entry["date"]: entry for entry in answer["per_day"]}


# --- the hand-computed windows --------------------------------------------------


def test_seven_days_are_the_raw_checks_counted_exactly(month_of_checks):
    assert read(month_of_checks, 7) == {
        "days": 7,
        "from": at(26, 11, 12, 0),  # the top of the window's first hour
        "to": NOW,
        "checks": 9,
        "outcomes": {"up": 5, "degraded": 1, "down": 3, "invalid": 0},
        # 8 outside maintenance, 3 of them down
        "uptime_percent": 62.5,
        "maintenance_percent": 0.01,  # 40 s of 7 days and 30 minutes
        "coverage_percent": 0.05,  # 320 s
        "unobserved_minutes": 10_104.0,
        "checks_due": 20_220,
        "completion_percent": 0.04,
        "slow_percent": 20.0,  # 1 of the 5 correct answers outside maintenance
        "status_classes": classes(**{"2xx": 5, "3xx": 1, "5xx": 1}),
        "status_codes": [
            {"code": 200, "name": "OK", "checks": 5},
            {"code": 301, "name": "Moved Permanently", "checks": 1},
            {"code": 520, "name": None, "checks": 1},
        ],
        "no_response": 2,
        "errors": errors(dns=1, wrong_status=1, blocked=1),
        # Nearest rank, as uptime over 7 days: the 9th of 9 and, of the correct
        # answers, the 6th of 6, both the 900 ms one.
        "p95_latency_ms": {"all": 900, "passing": 900},
        "per_day": None,
    }


def test_thirty_days_add_the_hours_and_the_checks_not_summed_up(month_of_checks):
    assert read(month_of_checks, 30) == {
        "days": 30,
        "from": at(3, 11, 12, 0),  # the top of the window's first hour
        "to": NOW,
        "checks": 13,
        "outcomes": {"up": 6, "degraded": 1, "down": 6, "invalid": 0},
        # 11 outside maintenance, 5 of them down
        "uptime_percent": 54.55,
        "maintenance_percent": 0.0,  # 80 s of 30 days and 30 minutes
        "coverage_percent": 0.01,  # 440 s
        "unobserved_minutes": 43_221.34,
        "checks_due": 86_460,
        "completion_percent": 0.01,
        "slow_percent": 16.67,  # 1 of 6
        "status_classes": classes(**{"2xx": 6, "3xx": 1, "5xx": 3}),
        "status_codes": [
            {"code": 200, "name": "OK", "checks": 6},
            {"code": 301, "name": "Moved Permanently", "checks": 1},
            {"code": 503, "name": "Service Unavailable", "checks": 2},
            {"code": 520, "name": None, "checks": 1},
        ],
        "no_response": 3,
        "errors": errors(wrong_status=3, timeout=1, dns=1, blocked=1),
        # From buckets, nearest rank: the 13th of 13 is the 5,000 ms timeout; the
        # 7th of the 7 correct answers is 900 ms.
        "p95_latency_ms": {
            "all": middle_of_bucket(5000),
            "passing": middle_of_bucket(900),
        },
        "per_day": None,
    }


def test_ninety_days_reach_the_oldest_hour_and_its_code_from_600_on(month_of_checks):
    answer = read(month_of_checks, 90)

    assert answer == {
        "days": 90,
        "from": at(4, 9, 12, 0),
        "to": NOW,
        "checks": 15,
        "outcomes": {"up": 7, "degraded": 1, "down": 7, "invalid": 0},
        "uptime_percent": 53.85,  # 7 of the 13 outside maintenance
        "maintenance_percent": 0.0,
        "coverage_percent": 0.0,
        "unobserved_minutes": 129_620.0,
        "checks_due": 259_260,
        "completion_percent": 0.0,
        "slow_percent": 14.29,  # 1 of 7
        "status_classes": classes(**{"2xx": 7, "3xx": 1, "5xx": 3, "other": 1}),
        "status_codes": [
            {"code": 200, "name": "OK", "checks": 7},
            {"code": 301, "name": "Moved Permanently", "checks": 1},
            {"code": 503, "name": "Service Unavailable", "checks": 2},
            {"code": 520, "name": None, "checks": 1},
            {"code": 999, "name": None, "checks": 1},
        ],
        "no_response": 3,
        "errors": errors(wrong_status=4, timeout=1, dns=1, blocked=1),
        "p95_latency_ms": {
            "all": middle_of_bucket(5000),
            "passing": middle_of_bucket(900),
        },
        "per_day": None,
    }
    assert sum(answer["status_classes"].values()) + answer["no_response"] == 15


def test_per_day_over_seven_days_is_exact_and_lists_every_day(month_of_checks):
    answer = read(month_of_checks, 7, per_day=True)

    by_date = days_of(answer)
    assert by_date.pop(date(2026, 11, 26)) == {
        "date": date(2026, 11, 26),
        **NO_CHECK_FROM_NOON,
    }
    assert list(by_date) == [
        date(2026, 11, 26) + timedelta(days=n) for n in range(1, 8)
    ]
    assert by_date.pop(date(2026, 12, 1)) == {
        "date": date(2026, 12, 1),
        "checks": 7,
        "outcomes": {"up": 4, "degraded": 1, "down": 2, "invalid": 0},
        "status_classes": classes(**{"2xx": 4, "3xx": 1, "5xx": 1}),
        "p95_latency_ms": {"passing": 900},  # the 5th of 80, 100, 100, 100, 900
        "coverage_percent": 0.27,  # 240 s of a day less 40 s
        "unobserved_minutes": 1435.34,
    }
    assert by_date.pop(date(2026, 12, 3)) == {
        "date": date(2026, 12, 3),
        "checks": 2,
        "outcomes": {"up": 1, "degraded": 0, "down": 1, "invalid": 0},
        "status_classes": classes(**{"2xx": 1}),
        "p95_latency_ms": {"passing": 160},
        "coverage_percent": 0.17,  # 80 s of 12 hours and 30 minutes
        "unobserved_minutes": 748.67,
    }
    assert by_date == {day: {"date": day, **NO_CHECK} for day in by_date}
    assert answer | {"per_day": None} == read(month_of_checks, 7)


def pop_the_days_of_23_november_and_1_and_3_december(
    by_date: dict[date, dict[str, Any]],
) -> None:
    assert by_date.pop(date(2026, 11, 23)) == {
        "date": date(2026, 11, 23),
        "checks": 4,
        "outcomes": {"up": 1, "degraded": 0, "down": 3, "invalid": 0},
        "status_classes": classes(**{"2xx": 1, "5xx": 2}),
        "p95_latency_ms": {"passing": middle_of_bucket(120)},
        "coverage_percent": 0.13,  # 120 s of a day less 40 s
        "unobserved_minutes": 1437.34,
    }
    assert by_date.pop(date(2026, 12, 1)) == {
        "date": date(2026, 12, 1),
        "checks": 7,
        "outcomes": {"up": 4, "degraded": 1, "down": 2, "invalid": 0},
        "status_classes": classes(**{"2xx": 4, "3xx": 1, "5xx": 1}),
        "p95_latency_ms": {"passing": middle_of_bucket(900)},
        "coverage_percent": 0.27,  # 240 s of a day less 40 s
        "unobserved_minutes": 1435.34,
    }
    assert by_date.pop(date(2026, 12, 3)) == {
        "date": date(2026, 12, 3),
        "checks": 2,
        "outcomes": {"up": 1, "degraded": 0, "down": 1, "invalid": 0},
        "status_classes": classes(**{"2xx": 1}),
        "p95_latency_ms": {"passing": middle_of_bucket(160)},
        "coverage_percent": 0.17,  # 80 s of 12 hours and 30 minutes
        "unobserved_minutes": 748.67,
    }


def test_per_day_over_30_days_reads_each_days_hours(month_of_checks):
    answer = read(month_of_checks, 30, per_day=True)

    by_date = days_of(answer)
    assert by_date.pop(date(2026, 11, 3)) == {
        "date": date(2026, 11, 3),
        **NO_CHECK_FROM_NOON,
    }
    assert list(by_date) == [
        date(2026, 11, 3) + timedelta(days=n) for n in range(1, 31)
    ]
    pop_the_days_of_23_november_and_1_and_3_december(by_date)
    assert by_date == {day: {"date": day, **NO_CHECK} for day in by_date}
    assert answer | {"per_day": None} == read(month_of_checks, 30)


def test_per_day_over_90_days_reaches_the_oldest_hour(month_of_checks):
    answer = read(month_of_checks, 90, per_day=True)

    by_date = days_of(answer)
    assert by_date.pop(date(2026, 9, 4)) == {
        "date": date(2026, 9, 4),
        **NO_CHECK_FROM_NOON,
    }
    assert list(by_date) == [date(2026, 9, 4) + timedelta(days=n) for n in range(1, 91)]
    assert by_date.pop(date(2026, 10, 24)) == {
        "date": date(2026, 10, 24),
        "checks": 2,
        "outcomes": {"up": 1, "degraded": 0, "down": 1, "invalid": 0},
        "status_classes": classes(**{"2xx": 1, "other": 1}),
        "p95_latency_ms": {"passing": middle_of_bucket(100)},
        "coverage_percent": 0.09,  # 80 s of a day
        "unobserved_minutes": 1438.67,
    }
    pop_the_days_of_23_november_and_1_and_3_december(by_date)
    assert by_date == {day: {"date": day, **NO_CHECK} for day in by_date}
    assert answer | {"per_day": None} == read(month_of_checks, 90)


@pytest.mark.parametrize("days", [7, 30, 90])
def test_uptime_and_its_maintenance_share_equal_the_uptime_endpoints(
    month_of_checks, days
):
    answer = read(month_of_checks, days)
    uptime = services.get_uptime(month_of_checks, days, now=NOW)

    assert (
        answer["uptime_percent"],
        answer["maintenance_percent"],
        answer["checks"],
        answer["p95_latency_ms"]["all"],
    ) == (
        uptime["uptime_percent"],
        uptime["maintenance_percent"],
        uptime["checks"],
        uptime["p95_latency_ms"],
    )


# --- the same checks, raw or summed up -------------------------------------------


def a_fortnight(monitor: Monitor, seed: int) -> None:
    """Checks every 20 minutes for 14 days before NOW, of every kind, at random."""
    rng = random.Random(seed)
    kinds = [
        ("up", 200, None),
        ("up", 204, None),
        ("up", 301, None),
        ("degraded", 200, None),
        ("down", 404, "wrong_status"),
        ("down", 503, "wrong_status"),
        ("down", 522, "wrong_status"),
        ("down", 999, "wrong_status"),
        ("down", 200, "assertion_failed"),
        ("down", 504, "timeout"),
        ("down", None, "timeout"),
        ("down", None, "dns"),
        ("down", None, "connection_refused"),
        ("down", None, "blocked"),
        ("down", None, "tls"),
        ("down", None, "error"),
    ]
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=NOW - timedelta(minutes=20 * n + 1),
            outcome=outcome,
            status_code=code,
            error_type=cause,
            latency_ms=rng.randint(1, 30_000),
            during_maintenance=rng.random() < 0.1,
        )
        for n in range(14 * 72)
        for outcome, code, cause in [rng.choice(kinds)]
    )


@pytest.mark.parametrize("behind", [timedelta(), timedelta(days=3)])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_summed_up_hours_give_the_counts_the_raw_checks_gave(monitor, seed, behind):
    """SG-4: the same checks, counted raw and then from their hours once the
    oldest have been deleted, by a roll-up on time or 3 days behind. Only the p95s
    may differ: exact, then from buckets."""
    a_fortnight(monitor, seed)
    raw = read(monitor, 30, per_day=True)

    retention.roll_up(NOW - behind)
    retention.prune(NOW - behind)
    gone = NOW - behind - timedelta(days=8)
    assert not Check.objects.filter(checked_at__lt=gone).exists()
    summed = read(monitor, 30, per_day=True)

    def counts(answer: dict[str, Any]) -> dict[str, Any]:
        return {
            **{k: v for k, v in answer.items() if k not in ("from", "p95_latency_ms")},
            "per_day": [
                {k: v for k, v in day.items() if k != "p95_latency_ms"}
                for day in answer["per_day"]
            ],
        }

    assert summed["checks"] == raw["checks"] == 14 * 72
    assert counts(summed) == counts(raw)


def test_a_check_where_the_summed_hours_end_is_counted_once(monitor):
    add(monitor, at(3, 12, 11, 0) - timedelta(microseconds=1), "up", 200, 10)
    add(monitor, at(3, 12, 11, 0), "down", 503, 10, "wrong_status")
    retention.roll_up(at(3, 12, 11, 6))
    assert retention.rolled_up_until() == at(3, 12, 11, 0)

    answer = read(monitor, 30, per_day=True)

    assert (answer["checks"], answer["outcomes"]) == (
        2,
        {"up": 1, "degraded": 0, "down": 1, "invalid": 0},
    )
    assert [code["code"] for code in answer["status_codes"]] == [200, 503]
    assert days_of(answer)[date(2026, 12, 3)]["checks"] == 2


def test_a_window_starts_at_the_top_of_its_first_hour_summed_up_or_not(monitor):
    add(monitor, at(3, 11, 12, 10), "up", 200, 10)  # 30 days and 20 minutes back
    add(monitor, at(3, 11, 12, 40), "up", 200, 10)
    raw = read(monitor, 30)
    raw_uptime = services.get_uptime(monitor, 30, now=NOW)

    retention.roll_up(NOW)
    summed = read(monitor, 30)
    summed_uptime = services.get_uptime(monitor, 30, now=NOW)

    assert (raw["from"], raw["checks"], raw_uptime["checks"]) == (
        at(3, 11, 12, 0),
        2,
        2,
    )
    assert (summed["from"], summed["checks"], summed_uptime["checks"]) == (
        at(3, 11, 12, 0),
        2,
        2,
    )


def test_from_the_hours_each_p95_is_the_bucket_at_its_rank(monitor):
    """40 checks: the 38th by latency; 38 correct answers: the 37th."""
    hour = at(23, 11, 8, 0)
    for minute in range(37):
        add(monitor, hour + timedelta(minutes=minute), "up", 200, 100)
    add(monitor, hour + timedelta(minutes=37), "up", 200, 400)
    for minute in (38, 39):
        add(monitor, hour + timedelta(minutes=minute), "down", None, 5000, "timeout")
    retention.roll_up(NOW)

    assert read(monitor, 30)["p95_latency_ms"] == {
        "all": middle_of_bucket(400),
        "passing": middle_of_bucket(100),
    }


@pytest.mark.parametrize("days", [7, 30])
def test_an_answer_after_timeout_s_is_a_timeout_and_still_counts_its_code(
    monitor, days
):
    add(monitor, NOW - timedelta(days=2), "down", 200, 6000, "timeout")
    add(monitor, NOW - timedelta(days=2, minutes=1), "down", None, 5000, "timeout")
    retention.roll_up(NOW)

    answer = read(monitor, days)

    assert answer["status_codes"] == [{"code": 200, "name": "OK", "checks": 1}]
    assert (answer["status_classes"], answer["no_response"]) == (
        classes(**{"2xx": 1}),
        1,
    )
    assert answer["errors"] == errors(timeout=2)


def test_with_no_correct_answer_slow_percent_and_the_passing_p95_are_null(monitor):
    add(monitor, NOW - timedelta(minutes=1), "down", 503, 10, "wrong_status")

    answer = read(monitor, 7)

    assert (answer["uptime_percent"], answer["slow_percent"]) == (0.0, None)
    assert answer["p95_latency_ms"] == {"all": 10, "passing": None}


# --- names, classes, nothing from the target ------------------------------------


@pytest.mark.parametrize(
    ("code", "status_class"),
    [
        (100, "1xx"),
        (199, "1xx"),
        (200, "2xx"),
        (399, "3xx"),
        (404, "4xx"),
        (599, "5xx"),
        (600, "other"),
        (999, "other"),
    ],
)
def test_each_code_counts_under_its_class_and_600_to_999_under_other(
    code, status_class
):
    assert breakdown.status_class(code) == status_class


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (200, "OK"),
        (103, "Early Hints"),
        (503, "Service Unavailable"),
        # Python 3.13 renamed these after RFC 9110: a rename shows here first.
        (413, "Content Too Large"),
        (422, "Unprocessable Content"),
        (104, None),
        (306, None),
        (520, None),
        (999, None),
    ],
)
def test_a_codes_name_is_pythons_or_null(code, name):
    assert breakdown.name_of(code) == name


def test_a_503_back_soon_is_named_service_unavailable_and_back_soon_is_nowhere(
    api, monitor, monkeypatch
):
    target = httpx.Client(
        transport=FakeTransport(
            lambda request: httpx.Response(
                503, extensions={"reason_phrase": b"Back Soon"}
            )
        ),
        trust_env=False,
    )
    assert target.get("http://target/").reason_phrase == "Back Soon"
    monkeypatch.setattr(outbound, "client", lambda: target)

    services.check_monitor(monitor)
    checked = api.post(reverse("monitor-check", args=[monitor.pk]))
    answer = api.get(reverse("monitor-breakdown", args=[monitor.pk]))

    assert checked.json()["status_code"] == 503
    assert answer.json()["status_codes"] == [
        {"code": 503, "name": "Service Unavailable", "checks": 1}
    ]
    assert "Back Soon" not in checked.content.decode() + answer.content.decode()


# --- windows with nothing, or with hours from before codes were kept ------------


@pytest.mark.parametrize("days", [7, 30])
def test_a_window_before_the_monitor_answers_zeros_and_nulls(monitor, days):
    alive_from(monitor, NOW)
    other = create_monitor(name="other")
    add(other, NOW - timedelta(days=3), "up", 200, 10)
    retention.roll_up(NOW)

    answer = read(monitor, days, per_day=True)

    assert {k: v for k, v in answer.items() if k not in ("from", "per_day")} == {
        "days": days,
        "to": NOW,
        "checks": 0,
        "outcomes": {"up": 0, "degraded": 0, "down": 0, "invalid": 0},
        "uptime_percent": None,
        "maintenance_percent": None,
        "coverage_percent": None,
        "unobserved_minutes": 0.0,
        "checks_due": 0,
        "completion_percent": None,
        "slow_percent": None,
        "status_classes": classes(),
        "status_codes": [],
        "no_response": 0,
        "errors": errors(),
        "p95_latency_ms": {"all": None, "passing": None},
    }
    assert answer["per_day"] == [
        {
            "date": entry["date"],
            **NO_CHECK,
            "coverage_percent": None,
            "unobserved_minutes": 0.0,
        }
        for entry in answer["per_day"]
    ]
    assert len(answer["per_day"]) == days + 1


def test_hours_summed_up_before_codes_were_kept_count_checks_but_no_response(
    monitor,
):
    """Such an hour has neither codes nor causes ({} both), though each of its
    checks had one or the other: its checks got answers nobody recorded."""
    CheckHour.objects.create(
        monitor=monitor,
        hour=at(20, 11, 9, 0),
        checks=5,
        failures=1,
        latency_buckets={"40": 5},
    )
    add(monitor, at(21, 11, 9, 0), "down", None, 10, "dns")
    retention.roll_up(NOW)

    answer = read(monitor, 30)

    assert (answer["checks"], answer["outcomes"]) == (
        6,
        {"up": 4, "degraded": 0, "down": 2, "invalid": 0},
    )
    assert (answer["status_codes"], answer["no_response"]) == ([], 1)
    assert answer["errors"] == errors(dns=1)


def test_slow_percent_is_the_share_of_the_time_up_that_was_slow(monitor):
    """SG-6: 90 up, 6 degraded, 4 down."""
    for n, outcome in enumerate(["up"] * 90 + ["degraded"] * 6 + ["down"] * 4):
        add(monitor, NOW - timedelta(minutes=n + 1), outcome, 200, 10)

    answer = read(monitor, 7)

    assert (answer["uptime_percent"], answer["slow_percent"]) == (96.0, 6.25)


# --- the endpoint ---------------------------------------------------------------


def breakdown_of(client, monitor: Monitor, **query):
    return client.get(reverse("monitor-breakdown", args=[monitor.pk]), query)


def test_the_endpoint_answers_seven_days_unless_told(api, monitor):
    add(monitor, timezone.now() - timedelta(minutes=1), "up", 200, 12)

    body = breakdown_of(api, monitor).json()

    assert (body["days"], body["checks"], body["outcomes"]["up"]) == (7, 1, 1)
    assert body["per_day"] is None


def test_per_day_on_the_endpoint_lists_dates_oldest_first(api, monitor):
    add(monitor, timezone.now() - timedelta(minutes=1), "up", 200, 12)

    body = breakdown_of(api, monitor, days=30, per="day").json()

    dates = [entry["date"] for entry in body["per_day"]]
    assert dates == sorted(dates)
    assert len(dates) == 31
    assert sum(entry["checks"] for entry in body["per_day"]) == 1


@pytest.mark.parametrize(
    ("query", "refused"),
    [
        ({"days": 10}, {"days": ['"10" is not a valid choice.']}),
        ({"per": "week"}, {"per": ['"week" is not a valid choice.']}),
    ],
)
def test_another_window_or_period_is_a_400(api, monitor, query, refused):
    response = breakdown_of(api, monitor, **query)

    assert (response.status_code, response.json()) == (400, refused)


def test_an_unknown_monitor_is_a_404(api):
    response = api.get(reverse("monitor-breakdown", args=[999_999]))

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Monitor 999999 not found."},
    )


@pytest.fixture
def erp_monitor(membership) -> Monitor:
    """In ERP, whose lead and member are below."""
    lead = membership_of(User.objects.create_user("lead@example.com"))
    member = membership_of(User.objects.create_user("member@example.com"))
    erp = create_team("ERP", {lead: TeamRole.LEAD, member: TeamRole.MEMBER})
    monitor = create_monitor(name="erp-login", team=erp)
    add(monitor, timezone.now() - timedelta(minutes=1), "up", 200, 12)
    return monitor


@pytest.mark.parametrize(
    "email",
    [
        "owner@example.com",
        "admin@example.com",
        "lead@example.com",
        "member@example.com",
        "in-no-team@example.com",
    ],
)
def test_every_member_reads_it_whatever_their_role(erp_monitor, email):
    roles = {"admin@example.com": Membership.Role.ADMIN}
    user = User.objects.filter(email=email).first() or User.objects.create_user(email)
    membership_of(user, role=roles.get(email))

    response = breakdown_of(client_for(user), erp_monitor)

    assert (response.status_code, response.json()["checks"]) == (200, 1)


def test_a_member_of_another_organization_gets_a_404(erp_monitor, globex):
    stranger = User.objects.create_user("gina@example.com")
    membership_of(stranger, globex)

    response = client_for(stranger).get(
        reverse("monitor-breakdown", args=[erp_monitor.pk])
    )

    assert (response.status_code, response.json()) == (404, {"detail": "Not found."})


def test_without_a_token_it_is_a_401(anon, monitor):
    assert breakdown_of(anon, monitor).status_code == 401


# --- what it costs --------------------------------------------------------------


def many_checks(monitor: Monitor, count: int) -> None:
    """`count` checks spread over the last 5.8 days, of four codes and two causes,
    written by Postgres: 100,000 take well under a second."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO checks (monitor_id, checked_at, outcome, status_code,
                                latency_ms, error_type, during_maintenance)
            SELECT %s, now() - n * %s * interval '1 second',
                   (ARRAY['up', 'degraded', 'down', 'down', 'down'])[1 + n %% 5],
                   (ARRAY[200, 200, 503, 999, NULL])[1 + n %% 5],
                   1 + n %% 3000,
                   (ARRAY[NULL, NULL, 'wrong_status', 'wrong_status', 'dns'])
                       [1 + n %% 5],
                   n %% 7 = 0
            FROM generate_series(1, %s) AS n
            """,
            [monitor.pk, 500_000 / count, count],
        )


# SET search_path into the organization, the token's user with their membership,
# the monitor; then, over 7 days, the counts and the p95s (and with per=day the
# p95 of each day); over 30 days, how far the roll-up got, the hours' sums, the
# hours' codes, causes and buckets, and the checks since; last, coverage.
QUERIES = {
    (7, None): 7,
    (7, "day"): 8,
    (30, None): 9,
    (30, "day"): 9,
    (90, None): 9,
}


@pytest.mark.parametrize(("days", "per"), list(QUERIES))
@pytest.mark.parametrize("checks", [10, 100_000])
def test_the_queries_are_the_same_for_10_checks_and_100000(
    api, monitor, django_assert_num_queries, days, per, checks
):
    many_checks(monitor, checks)
    retention.roll_up()
    query = {"days": days} | ({"per": per} if per else {})

    with django_assert_num_queries(QUERIES[(days, per)]):
        body = breakdown_of(api, monitor, **query).json()

    assert body["checks"] == checks


# Before the first roll-up a 30-day window is read from raw checks: how far the
# roll-up got, then the counts, the p95s and coverage (two) as over 7 days.
@pytest.mark.parametrize(("per", "queries"), [(None, 8), ("day", 9)])
@pytest.mark.parametrize("checks", [10, 100_000])
def test_before_any_hour_is_summed_up_the_queries_are_fixed_too(
    api, monitor, django_assert_num_queries, per, queries, checks
):
    many_checks(monitor, checks)
    query = {"days": 30} | ({"per": per} if per else {})

    with django_assert_num_queries(queries):
        body = breakdown_of(api, monitor, **query).json()

    assert body["checks"] == checks


# --- coverage -----------------------------------------------------------------------


def test_each_day_shows_its_time_and_the_top_level_sums_them(db):
    now = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    shop = alive_from(create_monitor(interval_s=3600), at(1, 12, 0, 0))
    for hour in range(24):
        if hour not in (2, 3, 4):
            add(shop, at(8, 12, hour, 0), "up", 200, 100)

    answer = services.get_breakdown(shop, 7, per_day=True, now=now)

    by_date = days_of(answer)
    # Three hours lost, less the ten seconds the check before them still stands for.
    assert by_date[date(2026, 12, 8)]["coverage_percent"] == 87.51
    assert by_date[date(2026, 12, 8)]["unobserved_minutes"] == 179.84
    assert by_date[date(2026, 12, 9)]["coverage_percent"] == 0.01
    assert by_date[date(2026, 12, 9)]["unobserved_minutes"] == 1439.84
    assert by_date[date(2026, 12, 10)]["coverage_percent"] == 0
    assert by_date[date(2026, 12, 10)]["unobserved_minutes"] == 360
    assert answer["unobserved_minutes"] == pytest.approx(
        7 * 1440 - 21 * 60 - 20 / 60, abs=0.01
    )
    assert (answer["checks"], answer["checks_due"]) == (21, 168)
    assert answer["uptime_percent"] == 100
