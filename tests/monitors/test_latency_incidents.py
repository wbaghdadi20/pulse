"""Slow responses: a threshold on the monitor or else its team's, `degraded` checks,
the `latency` incident a run of them opens, and what the status page shows
(docs/adr/0038). N = 3 and M = 2 unless a test says otherwise."""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import User
from core.db import database_clock
from monitors import alerting, incident_rules, services, status_page, tasks
from monitors.claims import Slot
from monitors.incidents import Action
from monitors.models import Alert, Check, CheckOutcome, Incident, Monitor
from monitors.thresholds import Threshold, ThresholdSource, degraded_latency
from monitors.verdict import Observation, Verdict, judge
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    default_owner,
    membership_of,
)
from tests.monitors.simulation import SLOW_MS, Simulation
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db

SLOW = {"status_code": 200, "latency_ms": 1200}
FAST = {"status_code": 200, "latency_ms": 300}
REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}


@pytest.fixture(autouse=True)
def n_and_m(settings):
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2


@pytest.fixture
def erp(acme) -> Team:
    """ERP, whose default is 800 ms."""
    return create_team("ERP", degraded_latency_ms=800)


@pytest.fixture
def erp_login(erp) -> Monitor:
    """In ERP, public, with no threshold of its own."""
    return create_monitor(name="erp-login", team=erp, is_public=True)


def check(monitor: Monitor, fake_check, times: int, **observed) -> None:
    fake_check(**observed)
    for _ in range(times):
        services.check_monitor(monitor)


def outcomes(monitor: Monitor) -> list[str]:
    return list(
        Check.objects.filter(monitor=monitor)
        .order_by("checked_at", "id")
        .values_list("outcome", flat=True)
    )


def open_of(monitor: Monitor, kind: str) -> list[Incident]:
    return list(
        Incident.objects.filter(monitor=monitor, kind=kind, resolved_at__isnull=True)
    )


def latency_incidents(monitor: Monitor) -> list[Incident]:
    return open_of(monitor, Incident.Kind.LATENCY)


def availability_incidents(monitor: Monitor) -> list[Incident]:
    return open_of(monitor, Incident.Kind.AVAILABILITY)


def page_state(monitor: Monitor) -> str:
    page = status_page.build_status_page()
    (entry,) = [m for m in page["monitors"] if m["id"] == monitor.pk]
    state: str = entry["state"]
    return state


def owner() -> Actor:
    return Actor.of(membership_of(default_owner()), SecondFactor.PROVEN)


def in_maintenance(monitor: Monitor) -> None:
    services.update_monitor(
        owner(), monitor, {"maintenance_until": timezone.now() + timedelta(hours=1)}
    )


def end_window(monitor: Monitor) -> None:
    monitor.maintenance_until = timezone.now() - timedelta(microseconds=1)
    monitor.save(update_fields=["maintenance_until"])


# --- where the threshold comes from -------------------------------------------------


def unsaved(own: int | None, team_default: int | None, in_a_team: bool = True):
    team = Team(name="ERP", degraded_latency_ms=team_default) if in_a_team else None
    return Monitor(
        name="m", timeout_s=5, interval_s=30, degraded_latency_ms=own, team=team
    )


def test_the_monitors_own_threshold_wins_over_its_teams():
    assert degraded_latency(unsaved(2000, 800)) == Threshold(
        2000, ThresholdSource.MONITOR
    )


def test_without_its_own_a_monitor_takes_its_teams_default():
    assert degraded_latency(unsaved(None, 800)) == Threshold(800, ThresholdSource.TEAM)


@pytest.mark.parametrize("in_a_team", [True, False])
def test_neither_set_is_no_threshold(in_a_team):
    assert degraded_latency(unsaved(None, None, in_a_team)) is None


def test_a_monitor_in_no_team_has_only_its_own():
    assert degraded_latency(unsaved(900, None, in_a_team=False)) == Threshold(
        900, ThresholdSource.MONITOR
    )


def test_a_threshold_says_where_it_came_from():
    assert str(Threshold(800, ThresholdSource.TEAM)) == "800 ms (team default)"
    assert str(Threshold(2000, ThresholdSource.MONITOR)) == "2000 ms (monitor)"


# --- judging ------------------------------------------------------------------------


def answer(status_code: int | None = 200, latency_ms: int = 1200, **fields):
    return Observation(status_code=status_code, latency_ms=latency_ms, **fields)


DEGRADED = Verdict(CheckOutcome.DEGRADED, None)
UP = Verdict(CheckOutcome.UP, None)


def test_a_correct_answer_slower_than_the_threshold_is_degraded():
    assert judge(answer(latency_ms=801), unsaved(None, None), 800) == DEGRADED


def test_an_answer_as_fast_as_the_threshold_is_up():
    assert judge(answer(latency_ms=800), unsaved(None, None), 800) == UP


def test_without_a_threshold_a_slow_answer_is_up():
    assert judge(answer(latency_ms=4999), unsaved(None, None), None) == UP


def test_a_slow_wrong_answer_is_down_not_degraded():
    assert judge(answer(503), unsaved(None, None), 800) == Verdict(
        CheckOutcome.DOWN, "wrong_status"
    )


def test_an_answer_after_timeout_s_is_a_timeout_never_degraded():
    assert judge(answer(latency_ms=5001), unsaved(None, None), 800) == Verdict(
        CheckOutcome.DOWN, "timeout"
    )


@pytest.mark.parametrize("error", ["timeout", "dns", "connection_refused", "blocked"])
def test_no_answer_is_down_whatever_its_latency(error):
    observed = answer(None, latency_ms=900, transport_error=error)

    assert judge(observed, unsaved(None, None), 800) == Verdict(
        CheckOutcome.DOWN, error
    )


def test_slow_assertions_that_hold_are_degraded():
    monitor = unsaved(None, None)
    monitor.assertions = {"status": "ok"}

    assert judge(answer(500, assertions_held=True), monitor, 800) == DEGRADED


# --- the latency incident -----------------------------------------------------------


def test_three_slow_answers_open_a_latency_incident_and_no_availability_one(
    erp_login, fake_check
):
    check(erp_login, fake_check, 2, **SLOW)
    assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)

    assert outcomes(erp_login) == ["degraded"] * 3
    (incident,) = latency_incidents(erp_login)
    assert incident.cause == "3 checks in a row slower than 800 ms (team default)"
    assert Alert.objects.filter(incident=incident, kind=Alert.Kind.OPENED).count() == 1
    assert availability_incidents(erp_login) == []
    assert page_state(erp_login) == "degraded"


def test_two_fast_answers_resolve_it_and_queue_its_resolved_alert(
    erp_login, fake_check
):
    check(erp_login, fake_check, 3, **SLOW)
    (incident,) = latency_incidents(erp_login)

    check(erp_login, fake_check, 1, **FAST)
    assert latency_incidents(erp_login) == [incident], "one fast answer is not enough"
    check(erp_login, fake_check, 1, **FAST)

    incident.refresh_from_db()
    assert incident.resolved_at is not None
    assert (
        Alert.objects.filter(incident=incident, kind=Alert.Kind.RESOLVED).count() == 1
    )
    assert page_state(erp_login) == "up"


def test_a_failed_check_holds_the_rule_back_until_it_leaves_the_window(
    erp_login, fake_check
):
    for observed in (SLOW, SLOW, {"ok": False}, SLOW, SLOW):
        check(erp_login, fake_check, 1, **observed)
        assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)

    assert outcomes(erp_login)[2] == "down"
    assert len(latency_incidents(erp_login)) == 1
    assert availability_incidents(erp_login) == []


def test_fast_answers_around_a_failed_check_resolve_it(erp_login, fake_check):
    check(erp_login, fake_check, 3, **SLOW)

    for observed in (FAST, {"ok": False}, FAST):
        check(erp_login, fake_check, 1, **observed)

    assert latency_incidents(erp_login) == []


def test_with_m_above_n_m_fast_answers_resolve_it(erp_login, fake_check, settings):
    settings.PULSE_FAIL_THRESHOLD = 2
    settings.PULSE_OK_THRESHOLD = 3
    check(erp_login, fake_check, 2, **SLOW)
    assert len(latency_incidents(erp_login)) == 1

    check(erp_login, fake_check, 2, **FAST)
    assert len(latency_incidents(erp_login)) == 1
    check(erp_login, fake_check, 1, **FAST)

    assert latency_incidents(erp_login) == []


def test_with_m_above_n_slow_answers_around_one_failure_open_one(
    erp_login, fake_check, settings
):
    """The cost ADR 0038 accepts: the window is M checks, the failure left out."""
    settings.PULSE_FAIL_THRESHOLD = 2
    settings.PULSE_OK_THRESHOLD = 4
    for observed in (SLOW, {"ok": False}):
        check(erp_login, fake_check, 1, **observed)
    assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)

    assert len(latency_incidents(erp_login)) == 1


def test_three_answers_slower_than_its_team_default_are_up_under_its_own_2000_ms(
    erp, fake_check
):
    report = create_monitor(name="erp-report", team=erp, degraded_latency_ms=2000)

    check(report, fake_check, 3, **SLOW)

    assert outcomes(report) == ["up"] * 3
    assert latency_incidents(report) == []


def test_answers_under_a_raised_threshold_do_not_count_in_the_run(
    erp_login, fake_check
):
    """The cause names the threshold in force, so every answer it counts is over it."""
    check(erp_login, fake_check, 2, status_code=200, latency_ms=900)
    services.update_monitor(owner(), erp_login, {"degraded_latency_ms": 1000})

    check(erp_login, fake_check, 2, **SLOW)
    assert outcomes(erp_login) == ["degraded"] * 4
    assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)
    (incident,) = latency_incidents(erp_login)
    assert incident.cause == "3 checks in a row slower than 1000 ms (monitor)"


def test_its_own_threshold_is_named_in_the_cause(fake_check):
    monitor = create_monitor(degraded_latency_ms=1000)

    check(monitor, fake_check, 3, **SLOW)

    (incident,) = latency_incidents(monitor)
    assert incident.cause == "3 checks in a row slower than 1000 ms (monitor)"


def test_both_kinds_open_together_and_resolve_on_their_own_rules(erp_login, fake_check):
    check(erp_login, fake_check, 3, **SLOW)
    check(erp_login, fake_check, 3, ok=False)
    assert len(latency_incidents(erp_login)) == len(availability_incidents(erp_login))
    assert len(latency_incidents(erp_login)) == 1
    assert page_state(erp_login) == "down"

    check(erp_login, fake_check, 2, **SLOW)
    assert availability_incidents(erp_login) == [], "slow answers are correct ones"
    assert len(latency_incidents(erp_login)) == 1
    assert page_state(erp_login) == "degraded"

    check(erp_login, fake_check, 2, **FAST)
    assert latency_incidents(erp_login) == []
    assert page_state(erp_login) == "up"


def test_evaluating_says_what_each_rule_did(erp_login, fake_check):
    check(erp_login, fake_check, 3, **SLOW)
    Incident.objects.filter(monitor=erp_login).delete()

    assert incident_rules.evaluate_incidents(erp_login) == {
        Incident.Kind.AVAILABILITY: Action.NOTHING,
        Incident.Kind.LATENCY: Action.OPEN,
    }


def test_a_removed_threshold_resolves_an_open_incident_after_m_checks(
    erp, erp_login, fake_check
):
    check(erp_login, fake_check, 3, **SLOW)
    erp.degraded_latency_ms = None
    erp.save(update_fields=["degraded_latency_ms"])

    check(erp_login, fake_check, 1, **SLOW)
    assert len(latency_incidents(erp_login)) == 1
    check(erp_login, fake_check, 1, **SLOW)

    assert outcomes(erp_login)[3:] == ["up", "up"]
    assert latency_incidents(erp_login) == []


def test_with_no_threshold_old_degraded_checks_open_nothing(monitor):
    for minutes in (3, 2, 1):
        Check.objects.create(
            monitor=monitor,
            checked_at=timezone.now() - timedelta(minutes=minutes),
            outcome=CheckOutcome.DEGRADED,
            status_code=200,
            latency_ms=1200,
        )

    assert (
        incident_rules.evaluate_incidents(monitor)[Incident.Kind.LATENCY]
        is Action.NOTHING
    )
    assert not Incident.objects.exists()


def test_its_alert_carries_the_kind(acme, erp_login, fake_check):
    check(erp_login, fake_check, 3, **SLOW)
    alert = Alert.objects.get(kind=Alert.Kind.OPENED)

    assert alert.notification is not None
    body = alert.notification.payload["body"]
    assert body["incident_kind"] == "latency"
    assert body["cause"] == "3 checks in a row slower than 800 ms (team default)"


def test_a_check_with_a_threshold_takes_no_more_queries_than_one_without(
    erp_login, fake_check, django_assert_num_queries
):
    fake_check(**SLOW)
    loaded = Monitor.objects.select_related("team").get(pk=erp_login.pk)

    # the database clock before the probe, the window read again with the open
    # incidents of both kinds, the check, last_checked_at, the window's checks, and the
    # transaction around the last four
    with django_assert_num_queries(7):
        services.check_monitor(loaded)


def test_the_scheduled_check_loads_the_monitor_with_its_team(
    erp_login, fake_check, django_assert_num_queries
):
    fake_check(**SLOW)
    slot = Slot(erp_login.pk, database_clock())

    # the monitor with its team, then the seven of a check (above)
    with django_assert_num_queries(8):
        tasks._check(erp_login.pk, slot)

    assert outcomes(erp_login) == ["degraded"]


# --- the same rule as availability, each kind on its own -----------------------------

OUTAGE, REPEAT, INTERMITTENT = "outage", "repeat", "intermittent"
LATENCY = Incident.Kind.LATENCY


@pytest.fixture
def simulation(erp_login, simulate) -> Simulation:
    """erp-login, checked every minute until now."""
    alive_from(erp_login, timezone.now() - timedelta(minutes=60))
    erp_login.interval_s = 60
    erp_login.save(update_fields=["interval_s"])
    simulated: Simulation = simulate(
        erp_login, start=timezone.now() - timedelta(minutes=60)
    )
    return simulated


def test_slow_answers_scattered_among_fast_ones_open_an_intermittent_incident(
    simulation,
):
    simulation.checks("SP" * 8)
    assert simulation.incidents(LATENCY) == []

    simulation.checks("S")
    (incident,) = simulation.incidents(LATENCY)
    assert incident.cause == (
        "9 of the last 17 answers slower than 800 ms (team default)"
    )
    assert (incident.pattern, incident.recovery_passes) == (INTERMITTENT, 10)
    assert (incident.error_type, incident.status_code) == (None, 200)

    simulation.checks("P" * 9)
    assert simulation.is_open(LATENCY)
    simulation.checks("P")
    assert not simulation.is_open(LATENCY)


def test_slow_again_soon_after_is_a_repeat(simulation):
    simulation.checks("SSSPP" + "SSSPP" + "SSS")

    assert simulation.patterns(LATENCY) == [OUTAGE, REPEAT]
    assert simulation.is_open(LATENCY)


def test_an_outage_between_slow_answers_does_not_join_them(simulation):
    simulation.checks("SS" + "F" * 5 + "S")

    assert simulation.incidents(LATENCY) == []


@pytest.mark.parametrize("failed", ["F", "FF", "FFFFF"])
def test_failed_checks_are_no_gap_in_checking_to_the_slow_share(simulation, failed):
    simulation.checks("SP" * 8 + failed + "S")

    (incident,) = simulation.incidents(LATENCY)
    assert incident.cause == (
        "9 of the last 17 answers slower than 800 ms (team default)"
    )


def test_lost_checks_longer_than_the_freshness_limit_restart_the_slow_share(simulation):
    simulation.checks("SP" * 8 + "..." + "S")

    assert simulation.incidents(LATENCY) == []


def test_failed_checks_do_not_use_up_the_passes_a_latency_incident_needs(simulation):
    simulation.checks("SP" * 8 + "S" + "P" * 9 + "F" * 40)
    assert simulation.is_open(LATENCY)

    simulation.checks("P")
    assert not simulation.is_open(LATENCY)


def test_a_failed_check_in_a_window_still_separates_the_slow_ones_around_it(simulation):
    simulation.checks("SP" * 6 + "S")
    simulation.change(
        maintenance_started_at=simulation.now,
        maintenance_until=simulation.now + timedelta(seconds=61),
    )

    simulation.checks("F" + "SPSPS")

    assert simulation.incidents(LATENCY) == [], "three slow answers since the window"


def slower_than(simulation: Simulation, ms: int) -> int:
    return Check.objects.filter(
        monitor_id=simulation.pk, outcome="degraded", latency_ms__gt=ms
    ).count()


@pytest.mark.parametrize("whose", ["the monitor's own", "its team's default"])
def test_answers_under_a_raised_threshold_do_not_count_in_the_share(
    simulation, erp, whose
):
    simulation.checks("SP" * 8)
    if whose == "the monitor's own":
        simulation.change(degraded_latency_ms=2000)
        named = "2000 ms (monitor)"
    else:
        Team.objects.filter(pk=erp.pk).update(degraded_latency_ms=2000)
        named = "2000 ms (team default)"

    simulation.checks("VP" * 8)
    assert simulation.incidents(LATENCY) == [], "eight answers are over 2,000 ms"

    simulation.checks("V")
    (incident,) = simulation.incidents(LATENCY)
    assert slower_than(simulation, 2000) == 9
    assert incident.cause == f"9 of the last 30 answers slower than {named}"
    assert incident.first_failed_at == simulation.now - timedelta(minutes=16)


def test_slow_answers_still_over_a_raised_threshold_count(simulation):
    simulation.checks("SP" * 8).change(degraded_latency_ms=SLOW_MS - 1)

    simulation.checks("S")

    (incident,) = simulation.incidents(LATENCY)
    assert incident.cause == "9 of the last 17 answers slower than 899 ms (monitor)"


def test_an_answer_as_fast_as_a_raised_threshold_does_not_count(simulation):
    simulation.checks("SP" * 8).change(degraded_latency_ms=SLOW_MS)

    simulation.checks("V")

    assert simulation.incidents(LATENCY) == []


def test_a_lowered_threshold_makes_no_earlier_answer_slow(simulation):
    simulation.change(degraded_latency_ms=2000).checks("S" * 16)
    simulation.change(degraded_latency_ms=800)

    simulation.checks("SS")
    assert simulation.incidents(LATENCY) == [], "two were judged slow"
    simulation.checks("S")
    assert simulation.patterns(LATENCY) == [OUTAGE]


def test_a_raised_threshold_does_not_turn_slow_answers_into_passes(simulation):
    """An open incident ends on outcomes as stored: two new fast answers."""
    simulation.checks("SSS").change(degraded_latency_ms=2000)

    simulation.checks("S")
    assert simulation.is_open(LATENCY), "one answer under the new threshold"
    simulation.checks("S")
    assert not simulation.is_open(LATENCY)


def test_an_ended_incident_of_one_kind_makes_no_repeat_of_the_other(simulation):
    simulation.checks("SSSPP" + "FFFPP" + "P" * 30 + "FFFPP" + "SSS")

    assert simulation.patterns(LATENCY) == [OUTAGE, OUTAGE]
    assert simulation.patterns() == [OUTAGE, OUTAGE]


def test_what_an_open_incident_still_needs_does_not_widen_the_other_kinds_window(
    simulation,
):
    """Ten passes are read for the slow spell; a daily outage looks back seven."""
    simulation.checks("SP" * 8 + "S" + "FFF" + "SS")
    simulation.change(interval_s=86_400)

    simulation.checks("SSSS" + "FFF")

    assert simulation.is_open(LATENCY)
    assert simulation.patterns() == [OUTAGE, OUTAGE]


def test_slow_answers_are_passes_to_an_outage_and_failures_are_nothing_to_slowness(
    simulation,
):
    """An intermittent outage and a slow spell at once: each ends on its own passes,
    with its own cause, evidence and alerts."""
    simulation.checks("FS" * 8 + "F")
    (outage,) = simulation.incidents()
    assert simulation.incidents(LATENCY) == [], "eight slow answers of eight"
    simulation.checks("S")
    (slow,) = simulation.incidents(LATENCY)

    assert outage.pattern == slow.pattern == INTERMITTENT
    assert outage.cause == "9 of the last 17 checks failed"
    assert (outage.error_type, outage.status_code) == ("wrong_status", 503)
    assert slow.cause == "9 of the last 9 answers slower than 800 ms (team default)"
    assert (slow.error_type, slow.status_code) == (None, 200)

    simulation.checks("S" * 9)
    assert not simulation.is_open(), "ten slow answers are ten correct ones"
    assert simulation.is_open(LATENCY)

    simulation.checks("PPPPP" + "F" + "PPPPP")
    assert not simulation.is_open(LATENCY), "the failure between is left out"
    assert len(simulation.incidents()) == 1

    for incident in (outage, slow):
        alerts = Alert.objects.filter(incident=incident).order_by("pk")
        assert [alert.kind for alert in alerts] == ["opened", "resolved"]
        for alert in alerts:
            assert alert.notification is not None
            body = alert.notification.payload["body"]
            assert (body["incident_kind"], body["cause"]) == (
                incident.kind,
                incident.cause,
            )


@pytest.mark.parametrize("slots", ["SSS", "SP" * 8 + "S", "SSSPP" + "SSS"])
def test_a_slow_monitor_is_degraded_and_never_down(api, simulation, slots):
    """However its incident opened: on the status page, in the API, in its uptime and
    in its alert."""
    simulation.checks(slots)
    monitor = simulation.monitor

    assert simulation.incidents() == []
    assert page_state(monitor) == "degraded"
    assert api.get(f"/monitors/{monitor.pk}/").json()["state"] == "degraded"
    assert api.get(f"/monitors/{monitor.pk}/uptime/").json()["uptime_percent"] == 100
    alert = Alert.objects.filter(kind=Alert.Kind.OPENED).latest("pk")
    assert alert.notification is not None
    message = alerting.render(alert.notification, timezone.now())
    assert "erp-login is slow: " in message.line
    assert "down" not in message.line + message.subject + message.text


# --- maintenance --------------------------------------------------------------------


def test_in_a_window_slow_checks_are_stored_and_no_incident_of_either_kind_opens(
    erp_login, fake_check
):
    in_maintenance(erp_login)

    check(erp_login, fake_check, 3, **SLOW)
    check(erp_login, fake_check, 3, ok=False)

    assert outcomes(erp_login) == ["degraded"] * 3 + ["down"] * 3
    assert set(
        Check.objects.filter(monitor=erp_login).values_list(
            "during_maintenance", flat=True
        )
    ) == {True}
    assert not Incident.objects.exists()


def test_one_opened_before_the_window_resolves_in_it_after_two_fast_checks(
    erp_login, fake_check
):
    check(erp_login, fake_check, 3, **SLOW)
    (incident,) = latency_incidents(erp_login)
    in_maintenance(erp_login)

    check(erp_login, fake_check, 1, **SLOW)
    check(erp_login, fake_check, 1, ok=False)
    check(erp_login, fake_check, 1, **FAST)
    assert latency_incidents(erp_login) == [incident]
    check(erp_login, fake_check, 1, **FAST)

    incident.refresh_from_db()
    assert incident.resolved_at is not None
    assert page_state(erp_login) == "maintenance"


def test_one_opened_by_hand_in_the_window_waits_for_its_end(erp_login, fake_check):
    in_maintenance(erp_login)
    planned = incident_rules.open_incident_for(
        erp_login, cause="slow while we migrate", kind=Incident.Kind.LATENCY
    )

    check(erp_login, fake_check, 3, **FAST)
    assert latency_incidents(erp_login) == [planned]

    end_window(erp_login)
    check(erp_login, fake_check, 2, **FAST)

    assert latency_incidents(erp_login) == []


def test_after_a_window_it_needs_n_slow_checks_made_after_it(erp_login, fake_check):
    in_maintenance(erp_login)
    check(erp_login, fake_check, 2, **SLOW)
    end_window(erp_login)

    check(erp_login, fake_check, 2, **SLOW)
    assert latency_incidents(erp_login) == [], "the window's slow checks do not count"

    check(erp_login, fake_check, 1, **SLOW)
    assert len(latency_incidents(erp_login)) == 1


def test_after_an_outage_that_spanned_the_window_its_slow_checks_count(
    erp_login, fake_check
):
    """While an outage from before the window is open, the window's checks are not
    maintenance (ADR 0037), so they are evidence for latency too: the one case
    where a latency incident needs fewer than N slow checks made after the window
    (ADR 0038, amended 2026-12-03)."""
    check(erp_login, fake_check, 3, ok=False)
    in_maintenance(erp_login)
    for observed in (SLOW, {"ok": False}, SLOW):
        check(erp_login, fake_check, 1, **observed)
    end_window(erp_login)
    assert len(availability_incidents(erp_login)) == 1

    check(erp_login, fake_check, 1, **SLOW)
    assert availability_incidents(erp_login) == []
    assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)
    assert len(latency_incidents(erp_login)) == 1, "two slow checks after the window"


def test_slow_answers_on_both_sides_of_a_window_do_not_join_when_m_is_above_n(
    erp_login, fake_check, settings
):
    settings.PULSE_FAIL_THRESHOLD = 2
    settings.PULSE_OK_THRESHOLD = 4
    check(erp_login, fake_check, 1, **SLOW)
    in_maintenance(erp_login)
    check(erp_login, fake_check, 2, **SLOW)
    end_window(erp_login)

    check(erp_login, fake_check, 1, **SLOW)
    assert latency_incidents(erp_login) == []

    check(erp_login, fake_check, 1, **SLOW)
    assert len(latency_incidents(erp_login)) == 1


def test_a_latency_incident_leaves_the_windows_checks_marked(erp_login, fake_check):
    """Only an outage from before the window does: Q10 names the availability one."""
    check(erp_login, fake_check, 3, **SLOW)
    in_maintenance(erp_login)

    check(erp_login, fake_check, 1, **SLOW)

    assert (
        Check.objects.filter(monitor=erp_login).latest("checked_at").during_maintenance
    )


# --- setting thresholds through the API ---------------------------------------------


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


@pytest.fixture
def people(erp):
    """erin leads ERP, dan is in it, carol is in no team, bob is an admin."""
    erin, dan = person("erin@example.com"), person("dan@example.com")
    for membership, role in ((erin, TeamRole.LEAD), (dan, TeamRole.MEMBER)):
        erp.members.create(membership=membership, role=role)
    person("carol@example.com")
    person("bob@example.com", Membership.Role.ADMIN)


def as_(email: str):
    return client_for(User.objects.get(email=email))


def test_a_team_member_sets_a_monitors_own_threshold(people, erp_login):
    response = as_("dan@example.com").patch(
        f"/monitors/{erp_login.pk}/", {"degraded_latency_ms": 1500}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["degraded_latency_ms"] == 1500
    assert response.json()["latency_threshold"] == {"ms": 1500, "source": "monitor"}


def test_the_answer_says_which_threshold_applies(api, erp_login):
    alone = create_monitor(name="alone")

    assert api.get(f"/monitors/{erp_login.pk}/").json()["latency_threshold"] == {
        "ms": 800,
        "source": "team",
    }
    shown = api.get(f"/monitors/{alone.pk}/").json()
    assert (shown["degraded_latency_ms"], shown["latency_threshold"]) == (None, None)


def test_a_monitor_is_created_with_its_threshold(api):
    response = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "degraded_latency_ms": 700}, format="json"
    )

    assert response.status_code == 201
    assert response.json()["latency_threshold"] == {"ms": 700, "source": "monitor"}


@pytest.mark.parametrize("value", [0, -1, 30_000])
def test_a_threshold_out_of_range_is_a_400(api, monitor, value):
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"degraded_latency_ms": value}, format="json"
    )

    assert response.status_code == 400
    assert list(response.json()) == ["degraded_latency_ms"]


@pytest.mark.parametrize("value", [5000, 5001])
def test_a_threshold_not_below_the_timeout_is_a_400(api, monitor, value):
    created = api.post(
        "/monitors/",
        {**MONITOR_PAYLOAD, "name": "new", "degraded_latency_ms": value},
        format="json",
    )
    patched = api.patch(
        f"/monitors/{monitor.pk}/", {"degraded_latency_ms": value}, format="json"
    )

    expected = {"degraded_latency_ms": ["Must be below timeout_s × 1000 (5000)."]}
    assert (created.status_code, created.json()) == (400, expected)
    assert (patched.status_code, patched.json()) == (400, expected)
    assert Monitor.objects.get(pk=monitor.pk).degraded_latency_ms is None


def test_lowering_the_timeout_under_the_threshold_is_a_400_on_the_threshold(api):
    monitor = create_monitor(degraded_latency_ms=3000)

    response = api.patch(f"/monitors/{monitor.pk}/", {"timeout_s": 3}, format="json")

    assert (response.status_code, response.json()) == (
        400,
        {"degraded_latency_ms": ["Must be below timeout_s × 1000 (3000)."]},
    )
    assert Monitor.objects.get(pk=monitor.pk).timeout_s == 5


def test_a_team_default_at_or_above_a_monitors_timeout_shows_but_never_degrades(
    api, fake_check
):
    slow_team = create_team("Batch", degraded_latency_ms=9000)
    monitor = create_monitor(team=slow_team)

    check(monitor, fake_check, 3, status_code=200, latency_ms=4900)

    assert outcomes(monitor) == ["up"] * 3
    assert api.get(f"/monitors/{monitor.pk}/").json()["latency_threshold"] == {
        "ms": 9000,
        "source": "team",
    }


def test_the_lead_sets_the_teams_default_and_every_member_reads_it(people, erp):
    response = as_("erin@example.com").patch(
        f"/teams/{erp.pk}/", {"degraded_latency_ms": 1200}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["degraded_latency_ms"] == 1200
    assert response.json()["name"] == "ERP"
    (listed,) = as_("carol@example.com").get("/teams/").json()["results"]
    assert listed["degraded_latency_ms"] == 1200


@pytest.mark.parametrize("email", ["bob@example.com", "owner@example.com"])
def test_the_owner_and_admins_set_any_teams_default(people, erp, email):
    default_owner()

    response = as_(email).patch(
        f"/teams/{erp.pk}/", {"degraded_latency_ms": 500}, format="json"
    )

    assert response.status_code == 200
    assert Team.objects.get(pk=erp.pk).degraded_latency_ms == 500


@pytest.mark.parametrize("email", ["dan@example.com", "carol@example.com"])
def test_a_team_member_and_a_member_in_no_team_may_not_set_it(people, erp, email):
    response = as_(email).patch(
        f"/teams/{erp.pk}/", {"degraded_latency_ms": 5000}, format="json"
    )

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert Team.objects.get(pk=erp.pk).degraded_latency_ms == 800


@pytest.mark.parametrize("value", [0, 30_000, "fast"])
def test_a_team_default_outside_1_to_29999_is_a_400(api, erp, value):
    response = api.patch(
        f"/teams/{erp.pk}/", {"degraded_latency_ms": value}, format="json"
    )

    assert response.status_code == 400
    assert list(response.json()) == ["degraded_latency_ms"]


def test_null_clears_a_teams_default(api, erp, erp_login):
    response = api.patch(
        f"/teams/{erp.pk}/", {"degraded_latency_ms": None}, format="json"
    )

    assert response.json()["degraded_latency_ms"] is None
    assert api.get(f"/monitors/{erp_login.pk}/").json()["latency_threshold"] is None


def test_a_team_is_created_with_no_default(api):
    response = api.post("/teams/", {"name": "Payroll"}, format="json")

    assert response.json()["degraded_latency_ms"] is None


# --- incidents opened by hand -------------------------------------------------------


def test_an_incident_opened_by_hand_may_be_a_latency_one(api, fake_check):
    monitor = create_monitor()

    response = api.post(
        f"/monitors/{monitor.pk}/incidents/", {"kind": "latency"}, format="json"
    )

    assert response.status_code == 201
    assert response.json()["kind"] == "latency"
    check(monitor, fake_check, 2, **FAST)
    assert latency_incidents(monitor) == [], "it resolves by the latency rule"


def test_one_opened_by_hand_after_fast_answers_resolves_at_the_next_check(
    api, fake_check
):
    """The last two correct answers are read, those made before it included."""
    monitor = create_monitor()
    check(monitor, fake_check, 2, **FAST)
    api.post(f"/monitors/{monitor.pk}/incidents/", {"kind": "latency"}, format="json")
    assert len(latency_incidents(monitor)) == 1

    check(monitor, fake_check, 1, **FAST)

    assert latency_incidents(monitor) == []


# --- what the status page shows -----------------------------------------------------


def test_the_public_page_shows_degraded_and_publishes_the_cause(
    anon, erp_login, fake_check
):
    check(erp_login, fake_check, 3, **SLOW)

    (entry,) = anon.get("/status").json()["monitors"]

    assert entry["state"] == "degraded"
    assert entry["incidents"][0]["kind"] == "latency"
    assert (
        entry["incidents"][0]["cause"]
        == "3 checks in a row slower than 800 ms (team default)"
    )


def test_a_public_monitor_in_maintenance_shows_maintenance(erp_login):
    in_maintenance(erp_login)

    assert page_state(erp_login) == "maintenance"


def test_an_outage_from_before_the_window_still_shows_down(erp_login, fake_check):
    check(erp_login, fake_check, 3, ok=False)
    in_maintenance(erp_login)

    assert page_state(erp_login) == "down"


def test_a_latency_incident_in_the_window_shows_degraded(erp_login, fake_check):
    check(erp_login, fake_check, 3, **SLOW)
    in_maintenance(erp_login)

    assert page_state(erp_login) == "degraded"


def test_once_the_window_ends_the_monitor_is_up(erp_login, fake_check):
    in_maintenance(erp_login)
    check(erp_login, fake_check, 1)  # checked in the window: not unknown after it
    end_window(erp_login)

    assert page_state(erp_login) == "up"


def test_a_window_set_through_the_api_reaches_a_page_already_cached(
    anon, api, erp_login, django_capture_on_commit_callbacks
):
    etag = anon.get("/status").headers["ETag"]
    until = (timezone.now() + timedelta(hours=1)).isoformat()

    with django_capture_on_commit_callbacks(execute=True):
        changed = api.patch(
            f"/monitors/{erp_login.pk}/", {"maintenance_until": until}, format="json"
        )

    assert changed.status_code == 200
    response = anon.get("/status", headers={"If-None-Match": etag})
    assert response.status_code == 200
    assert [m["state"] for m in response.json()["monitors"]] == ["maintenance"]


def test_the_live_page_draws_degraded_amber_and_maintenance_blue(anon):
    page = anon.get("/status/live").content.decode()

    assert "--degraded: #9a6700" in page
    assert "--maintenance: #0969da" in page
    for state in ("degraded", "maintenance"):
        assert f".{state} .state {{ color: var(--{state}); }}" in page


# --- ?in_maintenance ----------------------------------------------------------------


@pytest.fixture
def one_in_maintenance(db) -> list[Monitor]:
    """deploying is in a window, done's ended, idle never had one."""
    deploying = create_monitor(name="deploying")
    in_maintenance(deploying)
    done = create_monitor(name="done")
    in_maintenance(done)
    end_window(done)
    return [deploying, done, create_monitor(name="idle")]


@pytest.mark.parametrize(
    ("value", "names"),
    [("true", ["deploying"]), ("false", ["done", "idle"])],
)
def test_in_maintenance_lists_the_monitors_in_a_window_or_the_others(
    api, one_in_maintenance, value, names
):
    response = api.get(f"/monitors/?in_maintenance={value}")

    assert [m["name"] for m in response.json()["results"]] == names


def test_in_maintenance_and_team_combine(api, erp_login, one_in_maintenance):
    in_maintenance(erp_login)

    response = api.get(f"/monitors/?in_maintenance=true&team={erp_login.team_id}")

    assert [m["name"] for m in response.json()["results"]] == ["erp-login"]


@pytest.mark.parametrize("value", ["", "maybe"])
def test_in_maintenance_that_is_not_true_or_false_is_a_400(api, value):
    response = api.get(f"/monitors/?in_maintenance={value}")

    assert response.status_code == 400
    assert list(response.json()) == ["in_maintenance"]
