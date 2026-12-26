"""The state machine wired to the database: checks in -> incidents out.

test_incidents.py proves decide() is right. These prove evaluate_incidents()
feeds it the right data and acts on the answer.
"""

from dataclasses import replace
from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from monitors import incident_rules, services
from monitors.incidents import Action
from monitors.models import Alert, Check, Incident, Monitor
from orgs.policy import Actor, SecondFactor
from tests.conftest import MONITOR_PAYLOAD, create_monitor, default_owner, membership_of

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def thresholds(settings):
    # `settings` is pytest-django's fixture: changes are undone after each test.
    settings.PULSE_FAIL_THRESHOLD = 3
    settings.PULSE_OK_THRESHOLD = 2


def open_incidents(monitor):
    return Incident.objects.filter(monitor=monitor, resolved_at__isnull=True)


def availability(monitor) -> Action:
    return incident_rules.evaluate_incidents(monitor)[Incident.Kind.AVAILABILITY]


def test_three_failed_checks_open_one_incident(monitor, fake_check):
    fake_check(ok=False)

    services.check_monitor(monitor)
    services.check_monitor(monitor)
    assert open_incidents(monitor).count() == 0, "two failures are not enough"

    services.check_monitor(monitor)
    assert open_incidents(monitor).count() == 1

    services.check_monitor(monitor)  # a fourth failure
    assert open_incidents(monitor).count() == 1, "never opens twice"
    assert Incident.objects.filter(monitor=monitor).count() == 1


def test_incident_resolves_after_two_successes(monitor, fake_check):
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    incident = open_incidents(monitor).get()

    fake_check(ok=True)
    services.check_monitor(monitor)
    assert open_incidents(monitor).exists(), "one success is not enough"

    services.check_monitor(monitor)
    incident.refresh_from_db()
    assert incident.resolved_at is not None
    assert incident.closed_reason == Incident.ClosedReason.RECOVERED
    assert not open_incidents(monitor).exists()


def test_a_blip_does_not_open_an_incident(monitor, fake_check):
    for ok in [True, False, True]:
        fake_check(ok=ok)
        services.check_monitor(monitor)
    assert not Incident.objects.filter(monitor=monitor).exists()


def test_evaluate_reports_the_action_it_took(monitor, fake_check):
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    # The third check_monitor already opened it; evaluating again must not re-open.
    assert availability(monitor) is Action.NOTHING

    fake_check(ok=True)
    services.check_monitor(monitor)
    services.check_monitor(monitor)
    assert availability(monitor) is Action.NOTHING  # already resolved


def test_an_opened_incident_says_why(monitor, fake_check):
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    assert open_incidents(monitor).get().cause == "3 failed checks in a row"


def test_the_recovery_alert_says_why_the_incident_opened(monitor, fake_check):
    for ok in (False, False, False, True, True):
        fake_check(ok=ok)
        services.check_monitor(monitor)

    notification = Alert.objects.get(kind=Alert.Kind.RESOLVED).notification
    assert notification is not None
    assert notification.payload["body"]["cause"] == "3 failed checks in a row"


def test_incidents_are_per_monitor(monitor, fake_check):
    """An open incident on one monitor must not hide a new outage on another."""
    other = create_monitor(name="other")
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    assert open_incidents(monitor).count() == 1

    for _ in range(3):
        services.check_monitor(other)
    assert open_incidents(other).count() == 1
    assert open_incidents(monitor).count() == 1


def test_checks_are_read_in_time_order_not_insertion_order(monitor, fake_check):
    """A late-arriving old success (e.g. a backfill) must not mask three fresh failures."""
    fake_check(ok=False)
    services.check_monitor(monitor)
    services.check_monitor(monitor)
    Check.objects.create(  # older than the failures, but inserted after them
        monitor=monitor,
        checked_at=timezone.now() - timedelta(hours=1),
        outcome="up",
        status_code=200,
        latency_ms=1,
    )

    services.check_monitor(monitor)  # third failure in a row by time
    assert open_incidents(monitor).count() == 1


def test_losing_the_race_to_open_an_incident_is_not_an_error(
    monitor, fake_check, monkeypatch
):
    """Two checks end together, both read "no open incident", the other inserts first."""
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    before = incident_rules.reread_window(monitor)
    assert before is not None
    monkeypatch.setattr(
        incident_rules, "reread_window", lambda monitor: replace(before, open_now={})
    )

    assert availability(monitor) is Action.NOTHING
    assert open_incidents(monitor).count() == 1


def test_thresholds_come_from_settings(monitor, fake_check, settings):
    settings.PULSE_FAIL_THRESHOLD = 1
    fake_check(ok=False)
    services.check_monitor(monitor)
    assert open_incidents(monitor).count() == 1


# --- maintenance windows -----------------------------------------------------------


def owner() -> Actor:
    """acme's owner, who may change every monitor."""
    return Actor.of(membership_of(default_owner()), SecondFactor.PROVEN)


def in_maintenance(monitor):
    """Opens a window, as a PATCH of maintenance_until does: from now on."""
    services.update_monitor(
        owner(), monitor, {"maintenance_until": timezone.now() + timedelta(hours=1)}
    )


def end_window(monitor):
    """The window's end has passed."""
    monitor.maintenance_until = timezone.now() - timedelta(microseconds=1)
    monitor.save(update_fields=["maintenance_until"])


def marks(monitor):
    return list(
        Check.objects.filter(monitor=monitor)
        .order_by("checked_at", "id")
        .values_list("outcome", "during_maintenance")
    )


def check(monitor, fake_check, times, **observed):
    fake_check(**observed)
    for _ in range(times):
        services.check_monitor(monitor)


def test_in_maintenance_checks_are_saved_and_marked_but_no_incident_opens(
    monitor, fake_check
):
    in_maintenance(monitor)

    check(monitor, fake_check, 4, ok=False)

    assert marks(monitor) == [("down", True)] * 4
    assert not Incident.objects.filter(monitor=monitor).exists()
    assert not Alert.objects.exists()


def test_an_incident_opened_before_the_window_resolves_during_it(monitor, fake_check):
    check(monitor, fake_check, 3, ok=False)
    incident = open_incidents(monitor).get()
    in_maintenance(monitor)

    check(monitor, fake_check, 1, ok=False)
    check(monitor, fake_check, 2, ok=True)
    incident.refresh_from_db()
    assert incident.resolved_at is not None
    assert Alert.objects.filter(incident=incident, kind=Alert.Kind.RESOLVED).exists()

    check(monitor, fake_check, 1, ok=True)
    # Until it resolved, the outage counted in uptime; the window's checks after it
    # are left out.
    assert marks(monitor) == [
        ("down", False),
        ("down", False),
        ("down", False),
        ("down", False),
        ("up", False),
        ("up", False),
        ("up", True),
    ]


def test_an_incident_opened_before_the_window_stays_open_while_checks_fail(
    monitor, fake_check
):
    check(monitor, fake_check, 3, ok=False)
    in_maintenance(monitor)

    check(monitor, fake_check, 3, ok=False)

    assert open_incidents(monitor).count() == 1
    assert [marked for _, marked in marks(monitor)] == [False] * 6


def test_an_incident_opened_by_hand_during_the_window_waits_for_its_end(
    monitor, fake_check
):
    in_maintenance(monitor)
    planned = incident_rules.open_incident_for(monitor, cause="database upgrade")

    check(monitor, fake_check, 3, ok=True)

    planned.refresh_from_db()
    assert planned.resolved_at is None
    assert marks(monitor) == [("up", True)] * 3

    end_window(monitor)
    check(monitor, fake_check, 1, ok=True)

    planned.refresh_from_db()
    assert planned.resolved_at is not None


def test_after_the_window_an_incident_needs_n_failures_made_after_it(
    monitor, fake_check
):
    in_maintenance(monitor)
    check(monitor, fake_check, 2, ok=False)
    end_window(monitor)

    check(monitor, fake_check, 2, ok=False)
    assert not open_incidents(monitor).exists(), "the window's failures do not count"

    check(monitor, fake_check, 1, ok=False)
    assert open_incidents(monitor).count() == 1


def test_failures_on_both_sides_of_a_window_do_not_join_when_m_is_above_n(
    monitor, fake_check, settings
):
    settings.PULSE_FAIL_THRESHOLD = 2
    settings.PULSE_OK_THRESHOLD = 4
    check(monitor, fake_check, 1, ok=False)
    in_maintenance(monitor)
    check(monitor, fake_check, 2, ok=False)
    end_window(monitor)

    check(monitor, fake_check, 1, ok=False)
    assert not open_incidents(monitor).exists()

    check(monitor, fake_check, 1, ok=False)
    assert open_incidents(monitor).count() == 1


def test_a_window_ended_early_also_takes_n_failures_after_it(monitor, fake_check):
    in_maintenance(monitor)
    check(monitor, fake_check, 2, ok=False)
    services.update_monitor(owner(), monitor, {"maintenance_until": None})

    check(monitor, fake_check, 2, ok=False)
    assert not open_incidents(monitor).exists()

    check(monitor, fake_check, 1, ok=False)
    assert open_incidents(monitor).count() == 1


def test_moving_the_end_keeps_an_outage_from_before_the_window_judged(
    monitor, fake_check
):
    check(monitor, fake_check, 3, ok=False)
    in_maintenance(monitor)
    services.update_monitor(
        owner(), monitor, {"maintenance_until": timezone.now() + timedelta(hours=3)}
    )

    check(monitor, fake_check, 2, ok=True)

    assert not open_incidents(monitor).exists()
    assert [marked for _, marked in marks(monitor)] == [False] * 5


def test_moving_the_end_keeps_an_incident_opened_in_the_window_waiting(
    monitor, fake_check
):
    """Moving the end keeps the window's start: the planned outage stays one."""
    in_maintenance(monitor)
    planned = incident_rules.open_incident_for(monitor, cause="database upgrade")
    services.update_monitor(
        owner(), monitor, {"maintenance_until": timezone.now() + timedelta(hours=3)}
    )

    check(monitor, fake_check, 3, ok=True)

    planned.refresh_from_db()
    assert planned.resolved_at is None
    assert marks(monitor) == [("up", True)] * 3


def test_an_incident_that_outlives_its_window_is_an_outage_in_the_next(
    monitor, fake_check
):
    """Opened by hand during a window, still open after it: a window opened later
    starts after it, so it counts as an outage, as one from before that window."""
    in_maintenance(monitor)
    incident_rules.open_incident_for(monitor, cause="deploy")
    end_window(monitor)
    check(monitor, fake_check, 1, ok=False)
    in_maintenance(monitor)

    check(monitor, fake_check, 1, ok=False)
    check(monitor, fake_check, 2, ok=True)

    assert not open_incidents(monitor).exists()
    assert [marked for _, marked in marks(monitor)] == [False] * 4


def test_a_monitor_created_in_maintenance_marks_its_checks_and_opens_nothing(
    fake_check,
):
    created = services.create_monitor(
        owner(),
        {
            **MONITOR_PAYLOAD,
            "name": "fresh",
            "maintenance_until": timezone.now() + timedelta(hours=1),
        },
    )

    check(created, fake_check, 3, ok=False)

    assert marks(created) == [("down", True)] * 3
    assert not open_incidents(created).exists()


def test_a_window_opened_while_the_probe_ran_marks_the_check(monitor, fake_check):
    """The worker loaded the monitor before probing; a PATCH opened a window
    since. The check is judged against the window as stored when it is saved."""
    check(monitor, fake_check, 2, ok=False)
    loaded_before = Monitor.objects.get(pk=monitor.pk)
    in_maintenance(monitor)

    check(loaded_before, fake_check, 1, ok=False)

    assert marks(monitor)[-1] == ("down", True)
    assert not open_incidents(monitor).exists(), "the third failure is in the window"


def test_a_window_ended_while_the_probe_ran_leaves_the_check_unmarked(
    monitor, fake_check
):
    in_maintenance(monitor)
    loaded_before = Monitor.objects.get(pk=monitor.pk)
    services.update_monitor(owner(), monitor, {"maintenance_until": None})

    check(loaded_before, fake_check, 1, ok=False)

    assert marks(monitor) == [("down", False)]


def test_evaluate_reports_nothing_during_maintenance(monitor, fake_check):
    in_maintenance(monitor)
    check(monitor, fake_check, 3, ok=False)

    assert set(incident_rules.evaluate_incidents(monitor).values()) == {Action.NOTHING}


ENDED_INCIDENTS = """
INSERT INTO incidents (monitor_id, kind, opened_at, resolved_at, cause)
SELECT %(monitor)s, 'availability', ended - interval '5 minutes', ended, ''
FROM (
    SELECT %(now)s::timestamptz - n * interval '1 hour' AS ended
    FROM generate_series(1, 3000) AS n
) AS past
"""
INCIDENTS_READ = """
SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables
WHERE schemaname = current_schema() AND relname = 'incidents'
"""


def test_a_check_does_not_read_every_incident_its_monitor_ever_had(monitor):
    """Incidents are kept for good, and every check asks when the last one ended."""
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(ENDED_INCIDENTS, {"monitor": monitor.pk, "now": now})
        cursor.execute("ANALYZE incidents")
        cursor.execute(INCIDENTS_READ)
        (before,) = cursor.fetchone()

        standing = incident_rules.reread_window(monitor)

        cursor.execute(INCIDENTS_READ)
        (after,) = cursor.fetchone()
    assert standing is not None
    assert standing.last_ended == {"availability": now - timedelta(hours=1)}
    assert after - before <= len(Incident.Kind)


def test_a_check_in_a_window_reads_the_open_incident_and_nothing_more(
    monitor, fake_check, django_assert_num_queries
):
    in_maintenance(monitor)
    fake_check(ok=False)

    # the database clock before the probe, the window read again with its open
    # incident, the check, last_checked_at
    with django_assert_num_queries(4):
        services.check_monitor(monitor)


def test_a_check_outside_a_window_takes_as_many_queries_as_before(
    monitor, fake_check, django_assert_num_queries
):
    fake_check(ok=True)

    # the database clock before the probe, the window read again with its open
    # incident, the check, last_checked_at, the window's checks
    with django_assert_num_queries(5):
        services.check_monitor(monitor)
