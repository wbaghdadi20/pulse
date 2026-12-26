"""An `invalid` check judged nothing: Pulse could not tell whether the service
answered (docs/adr/0057). Every reader leaves it out like an hour without checks:
incidents, uptime, coverage, the hourly roll-up and the breakdown. The rows are
inserted directly; what writes them is tested with the references."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models import Max, Q

from monitors import incident_rules, retention, services, uptime, verdict
from monitors.incidents import Action
from monitors.models import Check, CheckHour, Incident, Monitor
from monitors.uptime import Coverage
from tests.conftest import create_monitor

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 3, 12, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def thresholds(settings):
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 3
    settings.PULSE_RAW_CHECK_DAYS = 7


def add(
    monitor: Monitor,
    at: datetime,
    outcome: str,
    *,
    latency_ms: int = 100,
    maintenance: bool = False,
) -> None:
    answered = outcome in ("up", "degraded")
    Check.objects.create(
        monitor=monitor,
        checked_at=at,
        outcome=outcome,
        status_code=200 if answered else (503 if outcome == "down" else None),
        latency_ms=latency_ms,
        error_type=None
        if answered
        else ("wrong_status" if outcome == "down" else "dns"),
        during_maintenance=maintenance,
    )


def in_a_row(monitor: Monitor, outcomes: list[str]) -> None:
    """After the monitor's newest check, a minute apart."""
    newest = Check.objects.filter(monitor=monitor).aggregate(at=Max("checked_at"))
    start = newest["at"] or NOW - HOUR
    for n, outcome in enumerate(outcomes, start=1):
        add(monitor, start + n * MINUTE, outcome)


def availability(monitor: Monitor) -> Action:
    return incident_rules.evaluate_incidents(monitor)[Incident.Kind.AVAILABILITY]


def open_incidents(monitor: Monitor) -> int:
    return Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).count()


# --- the verdict and the API ----------------------------------------------------------


def test_an_invalid_check_did_not_pass():
    assert verdict.passed("invalid") is False
    assert verdict.fast_answers(["up", "invalid", "degraded"]) == [True, False]


def test_the_latest_check_shows_an_invalid_one_as_not_passed(api, monitor):
    add(monitor, NOW - MINUTE, "up")
    add(monitor, NOW, "invalid")

    latest = api.get(f"/monitors/{monitor.pk}/").json()["latest_check"]

    assert (latest["outcome"], latest["ok"], latest["error_type"]) == (
        "invalid",
        False,
        "dns",
    )


# --- incidents ------------------------------------------------------------------------


def test_two_failures_and_invalid_checks_open_nothing(monitor):
    in_a_row(monitor, ["down", "down", "invalid", "invalid", "invalid"])

    assert availability(monitor) is Action.NOTHING
    assert open_incidents(monitor) == 0


def test_invalid_checks_between_failures_do_not_break_the_run(monitor):
    in_a_row(monitor, ["down", "down", "invalid", "down"])

    assert availability(monitor) is Action.OPEN
    assert open_incidents(monitor) == 1


def test_invalid_checks_never_resolve_an_open_incident(monitor):
    in_a_row(monitor, ["down"] * 3)
    assert availability(monitor) is Action.OPEN
    in_a_row(monitor, ["invalid"] * 5)

    assert availability(monitor) is Action.NOTHING
    assert open_incidents(monitor) == 1


def test_judged_checks_beyond_the_invalid_ones_still_resolve(monitor):
    in_a_row(monitor, ["down"] * 3)
    availability(monitor)
    in_a_row(monitor, ["up", "invalid", "invalid", "up", "invalid", "up"])

    assert availability(monitor) is Action.RESOLVE


# --- uptime ---------------------------------------------------------------------------


def judged_history(monitor: Monitor) -> None:
    """Judged checks over ten days: some hours summed up, the last ones raw."""
    for days_back, outcome, latency_ms in [
        (9, "up", 100),
        (9, "down", 300),
        (5, "up", 120),
        (5, "degraded", 900),
        (2, "down", 200),
        (0, "up", 80),
    ]:
        add(
            monitor,
            NOW - timedelta(days=days_back, minutes=20),
            outcome,
            latency_ms=latency_ms,
        )


def invalid_history(monitor: Monitor) -> None:
    """Invalid checks: in hours with judged ones, and in hours of their own, slow
    enough to move a p95 if they were counted."""
    for days_back, minutes in [(9, 21), (9, 200), (5, 300), (2, 19), (0, 10)]:
        add(
            monitor,
            NOW - timedelta(days=days_back, minutes=minutes),
            "invalid",
            latency_ms=9000,
            maintenance=minutes == 300,
        )


@pytest.fixture
def twins() -> tuple[Monitor, Monitor]:
    """The same judged checks; the second also has invalid ones. Rolled up and
    pruned as of NOW."""
    judged_only = create_monitor(name="judged only")
    with_invalid = create_monitor(name="with invalid")
    judged_history(judged_only)
    judged_history(with_invalid)
    invalid_history(with_invalid)
    retention.roll_up(NOW)
    retention.prune(NOW)
    return judged_only, with_invalid


@pytest.mark.parametrize("days", [1, 7, 30])
def test_invalid_checks_move_no_uptime_figure(twins, days):
    judged_only, with_invalid = twins

    assert services.get_uptime(with_invalid, days, NOW) == services.get_uptime(
        judged_only, days, NOW
    )


@pytest.mark.parametrize("days", [1, 30])
def test_a_window_of_invalid_checks_only_has_no_uptime(monitor, days):
    for days_back in (0, 3):
        add(monitor, NOW - timedelta(days=days_back, minutes=20), "invalid")
    retention.roll_up(NOW)
    retention.prune(NOW)

    shown = services.get_uptime(monitor, days, NOW)

    assert (shown["uptime_percent"], shown["checks"], shown["p95_latency_ms"]) == (
        None,
        0,
        None,
    )


def test_hours_of_invalid_checks_only_give_no_totals(monitor):
    add(monitor, NOW - timedelta(days=9), "invalid")
    retention.roll_up(NOW)
    retention.prune(NOW)

    assert uptime.totals(Q(monitor=monitor), 30, NOW) == {}


# --- coverage -------------------------------------------------------------------------


def made_two_days_ago() -> Monitor:
    monitor = create_monitor(interval_s=60)
    Monitor.objects.filter(pk=monitor.pk).update(created_at=NOW - timedelta(days=2))
    monitor.refresh_from_db()
    return monitor


def four_judged_hours_then_four_invalid(monitor: Monitor) -> None:
    start = retention.start_of_hour(NOW - timedelta(days=1))
    for hour in range(8):
        for minute in (5, 35):
            add(
                monitor,
                start + hour * HOUR + minute * MINUTE,
                "up" if hour < 4 else "invalid",
                maintenance=hour >= 6,
            )


def covered_last_day(monitor: Monitor) -> Coverage:
    days = uptime.coverage(Q(pk=monitor.pk), NOW - timedelta(days=1), NOW)
    return uptime.in_all(days.get(monitor.pk, {}))


def test_an_hour_of_invalid_checks_only_is_not_covered_nor_maintenance():
    monitor = made_two_days_ago()
    four_judged_hours_then_four_invalid(monitor)

    assert covered_last_day(monitor) == Coverage(counted=24, maintenance=0, covered=4)


def test_a_summed_up_hour_of_invalid_checks_only_is_not_covered_nor_maintenance():
    monitor = made_two_days_ago()
    four_judged_hours_then_four_invalid(monitor)
    retention.roll_up(NOW)

    assert CheckHour.objects.filter(monitor=monitor).count() == 8
    assert covered_last_day(monitor) == Coverage(counted=24, maintenance=0, covered=4)


# --- the hourly roll-up ---------------------------------------------------------------


def rolled(monitor: Monitor) -> list[Any]:
    return list(
        CheckHour.objects.filter(monitor=monitor)
        .order_by("hour")
        .values(
            "checks",
            "failures",
            "degraded",
            "maintenance_checks",
            "maintenance_failures",
            "latency_buckets",
            "passing_latency_buckets",
            "status_counts",
            "error_counts",
            "invalid_checks",
        )
    )


def test_the_roll_up_counts_invalid_checks_apart(monitor):
    eleven = datetime(2026, 12, 3, 11, 0, tzinfo=UTC)
    add(monitor, eleven + 5 * MINUTE, "up", latency_ms=100)
    add(monitor, eleven + 6 * MINUTE, "down", latency_ms=100)
    add(monitor, eleven + 7 * MINUTE, "invalid", latency_ms=9000)
    add(monitor, eleven + 8 * MINUTE, "invalid", latency_ms=9000, maintenance=True)
    add(monitor, eleven - HOUR, "invalid", latency_ms=9000)

    retention.roll_up(NOW)

    assert rolled(monitor) == [
        {
            "checks": 0,
            "failures": 0,
            "degraded": 0,
            "maintenance_checks": 0,
            "maintenance_failures": 0,
            "latency_buckets": {},
            "passing_latency_buckets": {},
            "status_counts": {},
            "error_counts": {},
            "invalid_checks": 1,
        },
        {
            "checks": 2,
            "failures": 1,
            "degraded": 0,
            "maintenance_checks": 0,
            "maintenance_failures": 0,
            "latency_buckets": {"48": 2},
            "passing_latency_buckets": {"48": 1},
            "status_counts": {"200": 1, "503": 1},
            "error_counts": {"wrong_status": 1},
            "invalid_checks": 2,
        },
    ]


def test_summing_an_hour_up_again_replaces_its_invalid_count(monitor):
    eleven = datetime(2026, 12, 3, 11, 0, tzinfo=UTC)
    add(monitor, eleven + 5 * MINUTE, "invalid")
    add(monitor, eleven + 6 * MINUTE, "up")
    retention.roll_up(NOW)
    CheckHour.objects.update(invalid_checks=7, checks=7)

    with connection.cursor() as cursor:
        cursor.execute(retention.ROLL_UP, {"start": eleven, "until": eleven + HOUR})

    assert rolled(monitor)[0] | {"latency_buckets": None} == {
        "checks": 1,
        "failures": 0,
        "degraded": 0,
        "maintenance_checks": 0,
        "maintenance_failures": 0,
        "latency_buckets": None,
        "passing_latency_buckets": {"48": 1},
        "status_counts": {"200": 1},
        "error_counts": {},
        "invalid_checks": 1,
    }


# --- the breakdown --------------------------------------------------------------------


def without_invalid(answer: dict[str, Any]) -> dict[str, Any]:
    """The answer with the invalid counts taken out, and those counts."""
    found = {"whole": answer["outcomes"].pop("invalid")}
    for day in answer["per_day"] or []:
        found[day["date"]] = day["outcomes"].pop("invalid")
    return {"answer": answer, "invalid": found}


@pytest.mark.parametrize("days", [7, 30])
def test_the_breakdown_counts_invalid_checks_apart_and_nothing_else_moves(twins, days):
    judged_only, with_invalid = twins

    plain = without_invalid(services.get_breakdown(judged_only, days, now=NOW))
    seen = without_invalid(services.get_breakdown(with_invalid, days, now=NOW))

    assert seen["answer"] == plain["answer"]
    assert seen["invalid"] == {"whole": 3 if days == 7 else 5}
    assert plain["invalid"] == {"whole": 0}


@pytest.mark.parametrize("days", [7, 30])
def test_the_breakdown_per_day_counts_invalid_checks_on_their_day(twins, days):
    judged_only, with_invalid = twins

    plain = without_invalid(
        services.get_breakdown(judged_only, days, per_day=True, now=NOW)
    )
    seen = without_invalid(
        services.get_breakdown(with_invalid, days, per_day=True, now=NOW)
    )

    assert seen["answer"] == plain["answer"]
    on_days = {day: n for day, n in seen["invalid"].items() if n}
    expected = {
        "whole": 3,
        datetime(2026, 11, 28, tzinfo=UTC).date(): 1,
        datetime(2026, 12, 1, tzinfo=UTC).date(): 1,
        datetime(2026, 12, 3, tzinfo=UTC).date(): 1,
    }
    if days == 30:
        expected |= {"whole": 5, datetime(2026, 11, 24, tzinfo=UTC).date(): 2}
    assert on_days == expected


def test_a_breakdown_of_invalid_checks_only_has_no_uptime(monitor):
    add(monitor, NOW - 10 * MINUTE, "invalid")

    answer = services.get_breakdown(monitor, 7, now=NOW)

    assert (answer["checks"], answer["outcomes"], answer["uptime_percent"]) == (
        0,
        {"up": 0, "degraded": 0, "down": 0, "invalid": 1},
        None,
    )
    assert (answer["no_response"], answer["errors"]["dns"]) == (0, 0)
    assert answer["p95_latency_ms"] == {"all": None, "passing": None}
