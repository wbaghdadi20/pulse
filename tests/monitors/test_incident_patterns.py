"""How incidents open and end over many checks, through services.check_monitor on a
simulated clock (docs/adr/0004, amended 2026-12-25). N = 3 and M = 2."""

from datetime import timedelta

import pytest

from monitors.models import Alert, Check, Incident, Monitor
from tests.conftest import create_monitor
from tests.monitors.simulation import Simulate

pytestmark = pytest.mark.django_db

MINUTE = 60
HOUR = 3600
DAY = 24 * HOUR
OUTAGE, REPEAT, INTERMITTENT = "outage", "repeat", "intermittent"
# Opens on its 17th check, the ninth failure.
EVERY_OTHER = "FP" * 8 + "F"


def every(interval_s: int) -> Monitor:
    return create_monitor(
        name=f"every {interval_s} s", interval_s=interval_s, timeout_s=5
    )


@pytest.fixture
def minutely() -> Monitor:
    return every(MINUTE)


@pytest.fixture
def daily() -> Monitor:
    return every(DAY)


def repeated(cycle: str, checks: int) -> str:
    return (cycle * (checks // len(cycle) + 1))[:checks]


# --- how many incidents a fault opens -----------------------------------------------


@pytest.mark.parametrize(
    ("cycle", "minutely", "half_daily", "daily"),
    [
        ("FP", 1, 1, 1),
        ("FFP", 1, 1, 1),
        ("FPP", 1, 1, 1),
        ("FFFPP", 2, 2, 2),
        ("FFPPPP", 1, 1, 8),
        ("FFFPPPP", 2, 2, 14),
        ("FFFPPPPP", 2, 13, 13),
        ("F" * 8 + "PP", 2, 2, 2),
        ("FFF" + "P" * 9, 2, 9, 9),
        ("F" * 10 + "P" * 40, 2, 2, 2),
    ],
)
def test_the_incidents_a_repeated_pattern_opens_in_100_checks(
    simulate: Simulate, cycle, minutely, half_daily, daily
):
    opened = {}
    for interval_s in (MINUTE, 12 * HOUR, DAY):
        simulation = simulate(every(interval_s), hourly_job=interval_s > MINUTE)
        simulation.checks(repeated(cycle, 100))
        opened[interval_s] = len(simulation.incidents())

    assert opened == {MINUTE: minutely, 12 * HOUR: half_daily, DAY: daily}


@pytest.mark.parametrize("failures", [1, 2, 3, 4, 9, 30])
def test_a_single_outage_opens_at_n_failures_and_ends_at_m_passes(
    simulate, minutely, failures
):
    simulation = simulate(minutely).checks("P" * 31)
    began = simulation.now
    simulation.checks("F" * failures + "P" * 12)

    if failures < 3:
        assert simulation.incidents() == []
        return
    (incident,) = simulation.incidents()
    assert incident.opened_at == began + timedelta(minutes=3)
    assert incident.resolved_at == began + timedelta(minutes=failures + 2)
    assert incident.pattern == OUTAGE


# --- the passes that end each pattern -----------------------------------------------


def test_an_intermittent_incident_opens_at_the_ninth_failure_and_ends_after_ten_passes(
    simulate, minutely
):
    simulation = simulate(minutely).checks(EVERY_OTHER[:-1])
    assert simulation.incidents() == []

    simulation.checks("F")
    assert simulation.patterns() == [INTERMITTENT]

    simulation.checks("P" * 9)
    assert simulation.is_open()
    simulation.checks("P")
    assert not simulation.is_open()


def test_a_second_outage_soon_after_the_first_is_a_repeat_and_ends_after_ten_passes(
    simulate, minutely
):
    simulation = simulate(minutely).checks("FFFPPFFF")
    assert simulation.patterns() == [OUTAGE, REPEAT]

    simulation.checks("P" * 9)
    assert simulation.is_open()
    simulation.checks("P")
    assert not simulation.is_open()


@pytest.mark.parametrize(
    ("interval_s", "passes", "expected"),
    [(MINUTE, 28, REPEAT), (MINUTE, 29, OUTAGE), (DAY, 5, REPEAT), (DAY, 6, OUTAGE)],
)
def test_a_repeat_is_an_end_among_the_windows_checks(
    simulate, interval_s, passes, expected
):
    """The check that ended the first and the one that opens the second are both among
    the newest 30, or a daily monitor's newest 7. The first ends at the second pass."""
    simulation = simulate(every(interval_s), hourly_job=interval_s == DAY)
    simulation.checks("FFF" + "P" * passes + "FFF")

    assert simulation.patterns() == [OUTAGE, expected]


def test_an_outage_that_turns_intermittent_stays_an_outage(simulate, minutely):
    simulation = simulate(minutely).checks("FFF" + "PF" * 12)
    assert simulation.patterns() == [OUTAGE]

    simulation.checks("PP")
    assert not simulation.is_open()

    simulation.checks("FFF")
    assert simulation.patterns() == [OUTAGE, REPEAT]


def test_failures_an_ended_incident_counted_open_no_other(simulate, minutely):
    """Twelve of the last 30 checks failed, all before the end."""
    simulation = simulate(minutely).checks("F" * 12 + "PP" + "P" + "F")

    assert simulation.patterns() == [OUTAGE]


# --- checks that say nothing --------------------------------------------------------


@pytest.mark.parametrize("missing", [".", "I"])
def test_a_missing_check_never_counts_towards_the_passes_that_end_an_incident(
    simulate, minutely, missing
):
    """The gaps, one of them hours long, keep the passes seen and add none."""
    simulation = simulate(minutely).checks(EVERY_OTHER)

    simulation.checks("PPP" + missing * 200 + "PPP" + missing * 2 + "PPP")
    assert simulation.is_open(), "nine passes"
    simulation.checks(missing * 20)
    assert simulation.is_open()

    simulation.checks("P")
    assert not simulation.is_open(), "the tenth"


@pytest.mark.parametrize("missing", [".", "I"])
def test_a_failure_after_a_gap_starts_the_passes_again(simulate, minutely, missing):
    simulation = simulate(minutely).checks(EVERY_OTHER)

    simulation.checks("P" * 9 + missing * 10 + "F" + "P" * 9)

    assert simulation.is_open()


def test_an_incident_still_ends_when_most_checks_are_lost(simulate, minutely):
    simulation = simulate(minutely).checks(EVERY_OTHER)

    simulation.checks("....P" * 10)

    assert not simulation.is_open()


@pytest.mark.parametrize("missing", [".", "I"])
def test_failures_in_a_row_are_counted_across_a_gap(simulate, minutely, missing):
    simulation = simulate(minutely).checks("F" + missing * 9 + "F" + missing * 9 + "F")

    assert simulation.patterns() == [OUTAGE]


@pytest.mark.parametrize("missing", [".", "I"])
@pytest.mark.parametrize(("slots", "expected"), [(2, [INTERMITTENT]), (3, [])])
def test_a_gap_over_the_freshness_limit_restarts_the_share(
    simulate, minutely, missing, slots, expected
):
    """180 s for a monitor checked every minute: two missing slots are 180 s apart."""
    simulation = simulate(minutely).checks(EVERY_OTHER[:-1] + missing * slots + "F")

    assert simulation.patterns() == expected


def test_a_gap_does_not_hide_that_the_previous_incident_was_recent(simulate, minutely):
    simulation = simulate(minutely).checks("FFFPP" + "." * 60 + "FFF")

    assert simulation.patterns() == [OUTAGE, REPEAT]


# --- maintenance and a restore ------------------------------------------------------


def in_maintenance(simulation, minutes: int) -> None:
    simulation.change(
        maintenance_started_at=simulation.now,
        maintenance_until=simulation.now + timedelta(minutes=minutes, seconds=1),
    )


def test_failures_before_or_in_a_window_never_join_the_share_after_it(
    simulate, minutely
):
    simulation = simulate(minutely).checks("FP" * 8)
    in_maintenance(simulation, minutes=5)

    simulation.checks("FFFFF" + "FPFPFPFPFPFPFPFP")
    assert simulation.incidents() == [], "eight failures since the window"

    simulation.checks("F")
    assert simulation.patterns() == [INTERMITTENT]


def test_a_window_does_not_hide_that_the_previous_incident_was_recent(
    simulate, minutely
):
    simulation = simulate(minutely).checks("FFFPP")
    in_maintenance(simulation, minutes=5)

    simulation.checks("PPPPP" + "FFF")

    assert simulation.patterns() == [OUTAGE, REPEAT]


def test_an_intermittent_incident_from_before_the_window_ends_in_it(simulate, minutely):
    simulation = simulate(minutely).checks(EVERY_OTHER)
    simulation.now += timedelta(seconds=1)
    in_maintenance(simulation, minutes=30)

    simulation.checks("P" * 9)
    assert simulation.is_open()
    simulation.checks("P")
    assert not simulation.is_open()


def test_the_first_incident_after_a_restore_is_never_a_repeat(simulate, minutely):
    simulation = simulate(minutely).checks("FFFPP" + "FP" * 6)
    simulation.change(restored_at=simulation.now + timedelta(seconds=1))

    simulation.checks("FP" * 5)
    assert len(simulation.incidents()) == 1, "failures from before it do not count"

    simulation.checks("FFF")
    assert simulation.patterns() == [OUTAGE, OUTAGE]


# --- an open incident keeps what it opened with -------------------------------------


def test_lengthening_the_interval_keeps_the_ten_passes_of_an_open_incident(
    simulate, minutely
):
    """Ten daily passes, with raw checks kept seven days and pruned every hour."""
    simulation = simulate(minutely, hourly_job=True).checks(EVERY_OTHER)

    simulation.change(interval_s=DAY).checks("P" * 9)
    assert simulation.is_open()
    simulation.checks("P")

    assert not simulation.is_open()
    (incident,) = simulation.incidents()
    assert (incident.pattern, incident.recovery_passes) == (INTERMITTENT, 10)


def test_shortening_the_interval_keeps_the_passes_of_an_open_incident(simulate, daily):
    simulation = simulate(daily).checks("FPFPF")
    assert simulation.patterns() == [INTERMITTENT]

    simulation.change(interval_s=MINUTE).checks("PP")
    assert simulation.is_open()
    simulation.checks("P")

    assert not simulation.is_open()
    assert simulation.incidents()[0].recovery_passes == 3


def test_changing_the_settings_changes_nothing_about_an_open_incident(
    simulate, daily, settings
):
    simulation = simulate(daily, hourly_job=True).checks("FPFPF")
    settings.PULSE_RAW_CHECK_DAYS = 1
    settings.PULSE_FAIL_THRESHOLD = 1
    settings.PULSE_OK_THRESHOLD = 1

    simulation.checks("PP")
    assert simulation.is_open()
    simulation.checks("P")

    assert not simulation.is_open()
    (incident,) = simulation.incidents()
    assert (incident.pattern, incident.recovery_passes) == (INTERMITTENT, 3)


def test_raising_m_does_not_delay_an_open_outage(simulate, minutely, settings):
    simulation = simulate(minutely).checks("FFF")
    settings.PULSE_OK_THRESHOLD = 5

    simulation.checks("PP")

    assert not simulation.is_open()


def test_old_slow_checks_do_not_join_the_share_of_a_faster_interval(simulate, daily):
    simulation = simulate(daily).checks("FPPPPPF").change(interval_s=MINUTE)

    simulation.checks("F")
    assert simulation.incidents() == []

    simulation.checks("F")
    assert simulation.patterns() == [OUTAGE], "the run counts them"


def test_an_interval_changed_while_the_probe_ran_is_the_one_judged_with(
    simulate, minutely, monkeypatch
):
    """Daily, three failures in seven are enough; the worker loaded it as minutely."""
    simulation = simulate(minutely).change(interval_s=DAY).checks("FPFP")
    simulation.change(interval_s=MINUTE)
    probe = simulation.probe

    def slow_probe(monitor):
        simulation.change(interval_s=DAY)
        return probe(monitor)

    monkeypatch.setattr("monitors.services.probe", slow_probe)
    simulation.now += timedelta(days=1)
    simulation.checks("F")

    (incident,) = simulation.incidents()
    assert (incident.pattern, incident.interval_s) == (INTERMITTENT, DAY)


# --- incidents the rules did not open -----------------------------------------------


def test_an_incident_the_previous_release_opened_ends_after_m_passes(
    simulate, minutely
):
    simulation = simulate(minutely).checks("P")
    Incident.objects.create(monitor=minutely, opened_at=simulation.now)

    simulation.checks("FP")
    assert simulation.is_open()
    simulation.checks("P")
    assert not simulation.is_open()

    simulation.checks("FFF")
    assert simulation.patterns() == [None, REPEAT]


# --- the evidence kept with an incident ---------------------------------------------


def evidence(incident: Incident) -> dict[str, object]:
    return {
        name: getattr(incident, name)
        for name in (
            "pattern",
            "recovery_passes",
            "fail_threshold",
            "interval_s",
            "error_type",
            "status_code",
            "cause",
        )
    }


def first_failure(monitor: Monitor) -> Check:
    return Check.objects.filter(monitor=monitor, outcome="down").earliest("checked_at")


def test_an_outage_keeps_its_first_failure_and_its_last_error(simulate, minutely):
    (incident,) = simulate(minutely).checks("PPFFT").incidents()

    assert evidence(incident) == {
        "pattern": OUTAGE,
        "recovery_passes": 2,
        "fail_threshold": 3,
        "interval_s": MINUTE,
        "error_type": "timeout",
        "status_code": None,
        "cause": "3 failed checks in a row",
    }
    assert incident.first_failed_at == first_failure(minutely).checked_at


def test_an_intermittent_incident_keeps_the_first_failure_counted(simulate, minutely):
    (incident,) = simulate(minutely).checks(EVERY_OTHER).incidents()

    assert evidence(incident) == {
        "pattern": INTERMITTENT,
        "recovery_passes": 10,
        "fail_threshold": 9,
        "interval_s": MINUTE,
        "error_type": "wrong_status",
        "status_code": 503,
        "cause": "9 of the last 17 checks failed",
    }
    assert incident.first_failed_at == first_failure(minutely).checked_at


def test_a_repeat_counts_from_its_own_first_failure(simulate, minutely):
    simulation = simulate(minutely).checks("FFFPP")
    ended = simulation.now

    simulation.checks("PFFF")

    _, again = simulation.incidents()
    assert again.first_failed_at == ended + timedelta(minutes=2)
    assert (again.pattern, again.fail_threshold, again.cause) == (
        REPEAT,
        3,
        "3 failed checks in a row",
    )


def test_each_incident_sends_one_opening_and_one_ending(simulate, minutely):
    simulation = simulate(minutely).checks("FFFPP" + "FFF" + "P" * 12)

    assert simulation.patterns() == [OUTAGE, REPEAT]
    for incident in simulation.incidents():
        kinds = Alert.objects.filter(incident=incident).order_by("pk")
        assert [alert.kind for alert in kinds] == ["opened", "resolved"]
