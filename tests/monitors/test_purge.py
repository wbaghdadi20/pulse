"""The purge of a deleted monitor (monitors/purge.py, docs/adr/0059): gone with its
checks, hours, incidents and alerts once past purge_after, its daily figures, what
the report needs and its stripped delivery history kept; left for a later run while
its days are not stored or a delivery about it is being sent under its lease. The
delivery history in detail: test_purge_history.py."""

import logging
import uuid
from datetime import UTC, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from audit.models import AuditEvent
from core.db import database_clock
from monitors import daily, purge, rollup
from monitors.alerting import group_key_for_monitor
from monitors.models import (
    Alert,
    Check,
    CheckDay,
    CheckHour,
    Incident,
    IncidentSummary,
    Monitor,
    MonitorIntervalPeriod,
    MonitorTargetVersion,
    MonitorTeamPeriod,
    PurgedMonitor,
)
from notifications.models import (
    NOT_SENT,
    Delivery,
    DeliveryAttempt,
    Notification,
    Reason,
)
from orgs.purge import DELIVERIES_IN_FLIGHT, Gone, Purged, Waiting
from orgs.purge import run as purge_run
from tests.conftest import create_destination, create_monitor, create_team
from tests.monitors.test_daily_figures import alive_from
from tests.monitors.test_reliability import all_rolled_until, day_row
from tests.monitors.whole_report import whole_report

pytestmark = pytest.mark.django_db

NAME = "erp-login"
URL = "https://erp.client-x.example/health?key=s3cret"


def deleted(monitor: Monitor, days_ago: int = 10, due: bool = True) -> Monitor:
    """Deleted `days_ago`, its purge_after a minute before the database's clock,
    or a minute after it."""
    clock = database_clock()
    Monitor.all_objects.filter(pk=monitor.pk).update(
        deleted_at=clock - timedelta(days=days_ago),
        purge_after=clock + timedelta(minutes=-1 if due else 1),
    )
    return Monitor.all_objects.get(pk=monitor.pk)


def days_stored() -> None:
    """Every day up to yesterday counts as stored."""
    all_rolled_until(database_clock().date() - timedelta(days=1))


def notification_about(
    monitor: Monitor, status: str = "sent", lease: timedelta = timedelta(minutes=1)
) -> Delivery:
    """A "sending" one's lease ends `lease` from now."""
    note = Notification.objects.create(
        kind="incident.opened",
        payload={"body": {"monitor": monitor.name}},
        dedup_key=f"alert:{uuid.uuid4()}",
        ordering_key=f"incident:{monitor.pk}",
        sequence=1,
        closes=False,
        group_key=group_key_for_monitor(monitor.pk),
        occurred_at=database_clock(),
    )
    at = database_clock()
    fields: dict[str, Any] = {"status": status}
    if status == "sent":
        fields["sent_at"] = at
    if status == "sending":
        fields |= {"lease_token": uuid.uuid4(), "lease_expires_at": at + lease}
    if status in NOT_SENT:
        fields["reason"] = Reason.RECEIVER_REFUSED
    delivery = Delivery.objects.create(
        notification=note,
        destination=create_destination(name=f"hook {uuid.uuid4()}"),
        ordering_key=note.ordering_key,
        sequence=1,
        next_attempt_at=at,
        age_from=at,
        **fields,
    )
    DeliveryAttempt.objects.create(delivery=delivery, number=1, started_at=at)
    return delivery


def with_history(monitor: Monitor) -> Monitor:
    """Two checks, an hour's sums, an incident with its alert, a notification
    delivered with its attempt."""
    at = database_clock() - timedelta(days=12)
    Check.objects.bulk_create(
        Check(
            monitor=monitor,
            checked_at=at + timedelta(minutes=n),
            outcome="up",
            latency_ms=40,
        )
        for n in range(2)
    )
    CheckHour.objects.create(
        monitor=monitor, hour=at, checks=2, failures=0, latency_buckets={}
    )
    incident = Incident.objects.create(
        monitor=monitor,
        opened_at=at,
        resolved_at=at + timedelta(hours=1),
        cause="DNS provider down",
    )
    Alert.objects.create(incident=incident, kind="opened")
    notification_about(monitor)
    return monitor


@pytest.fixture
def due(acme) -> Monitor:
    days_stored()
    return deleted(with_history(create_monitor(name=NAME, url=URL)))


def everything_of(monitor: Monitor) -> dict[str, Any]:
    """Its rows, and whether its notifications are whole or stripped."""
    group = group_key_for_monitor(monitor.pk)
    return {
        "monitor": Monitor.all_objects.filter(pk=monitor.pk).count(),
        "checks": Check.objects.filter(monitor_id=monitor.pk).count(),
        "hours": CheckHour.objects.filter(monitor_id=monitor.pk).count(),
        "incidents": Incident.objects.filter(monitor_id=monitor.pk).count(),
        "alerts": Alert.objects.filter(incident__monitor_id=monitor.pk).count(),
        "notifications": Notification.objects.filter(group_key=group).count(),
        "deliveries": Delivery.objects.filter(notification__group_key=group).count(),
        "attempts": DeliveryAttempt.objects.filter(
            delivery__notification__group_key=group
        ).count(),
        "stripped": Notification.objects.filter(
            group_key=group, content_purged_at__isnull=False
        ).count(),
    }


def purged_with_history(notifications: int) -> dict[str, int]:
    """What everything_of says once purged: its own rows gone, every notification,
    delivery and attempt kept and stripped."""
    return {
        "monitor": 0,
        "checks": 0,
        "hours": 0,
        "incidents": 0,
        "alerts": 0,
        "notifications": notifications,
        "deliveries": notifications,
        "attempts": notifications,
        "stripped": notifications,
    }


# --- what goes, what stays ---------------------------------------------------------


def test_a_monitor_past_its_purge_after_goes_and_its_history_is_stripped(due):
    not_yet = deleted(with_history(create_monitor(name="not-yet")), due=False)
    live = with_history(create_monitor(name=NAME))
    before = {each.pk: everything_of(each) for each in (not_yet, live)}

    outcome = purge.purge(due.pk)

    assert outcome == Purged(
        {
            "alerts": 1,
            "incidents": 1,
            "checks": 2,
            "hours": 1,
            "notifications_stripped": 1,
            "deliveries_stripped": 1,
            "attempts_stripped": 1,
            "deliveries_ended": 0,
            "deliveries_failed": 0,
            "deliveries_expired": 0,
        }
    )
    assert everything_of(due) == purged_with_history(1)
    assert {each.pk: everything_of(each) for each in (not_yet, live)} == before


def test_what_it_leaves_is_ids_times_and_endings(due):
    incident = Incident.objects.get(monitor=due)

    purge.purge(due.pk)

    kept = PurgedMonitor.objects.get(pk=due.pk)
    assert (kept.team_id, kept.deleted_at, kept.purge_after) == (
        None,
        due.deleted_at,
        due.purge_after,
    )
    summary = IncidentSummary.objects.get(pk=incident.pk)
    assert (
        summary.monitor_id,
        summary.kind,
        summary.opened_at,
        summary.resolved_at,
        summary.closed_reason,
    ) == (due.pk, "availability", incident.opened_at, incident.resolved_at, "recovered")


def test_its_daily_figures_stay(due):
    day_row(due, database_clock().date() - timedelta(days=12), checks=2)

    purge.purge(due.pk)

    assert CheckDay.objects.filter(monitor_id=due.pk).count() == 1


def test_checks_and_hours_go_in_one_statement_each(due):
    with CaptureQueriesContext(connection) as queries:
        purge.purge(due.pk)

    deletes = [q["sql"] for q in queries if q["sql"].startswith("DELETE FROM")]
    assert sum(sql.startswith('DELETE FROM "checks"') for sql in deletes) == 1
    assert sum(sql.startswith('DELETE FROM "check_hours"') for sql in deletes) == 1


def test_one_audit_entry_by_the_system_with_times_and_counts_only(due):
    purge.purge(due.pk)

    (entry,) = AuditEvent.objects.filter(action="monitor.purged")
    assert (entry.actor_email, entry.target_type, entry.target_id) == (
        "system",
        "monitor",
        due.pk,
    )
    assert set(entry.changes) == {
        "deleted_at",
        "purge_after",
        "purged_at",
        "alerts",
        "incidents",
        "checks",
        "hours",
        "notifications_stripped",
        "deliveries_stripped",
        "attempts_stripped",
        "deliveries_ended",
        "deliveries_failed",
        "deliveries_expired",
    }
    assert NAME not in str(entry.changes) and "client-x" not in str(entry.changes)


def test_no_name_url_or_cause_is_logged(due, caplog):
    caplog.set_level(logging.DEBUG)

    purge_run()

    assert "purged" in caplog.text
    for secret in (NAME, "client-x", "DNS provider"):
        assert secret not in caplog.text


def test_an_incident_still_open_ends_at_the_deletion(acme, caplog):
    days_stored()
    monitor = deleted(create_monitor())
    assert monitor.deleted_at is not None
    opened = Incident.objects.create(
        monitor=monitor, opened_at=monitor.deleted_at - timedelta(hours=1)
    )
    later = Incident.objects.create(
        monitor=monitor,
        kind="latency",
        opened_at=monitor.deleted_at + timedelta(minutes=5),
    )

    purge.purge(monitor.pk)

    ends = dict(
        IncidentSummary.objects.values_list("id", "resolved_at").filter(
            monitor_id=monitor.pk
        )
    )
    assert ends == {opened.pk: monitor.deleted_at, later.pk: later.opened_at}
    assert set(
        IncidentSummary.objects.filter(monitor_id=monitor.pk).values_list(
            "closed_reason", flat=True
        )
    ) == {"monitor_deleted"}
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert str(opened.pk) in warning.getMessage()


def test_its_team_is_kept_and_its_open_period_closed(acme, settings):
    days_stored()
    team = create_team("ERP")
    monitor = deleted(create_monitor(team=team))

    purge.purge(monitor.pk)

    assert PurgedMonitor.objects.get(pk=monitor.pk).team_id == team.pk
    (period,) = MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk)
    assert period.until is not None
    settings.PULSE_DAILY_ROLLUP_DAYS = 92
    daily.forget_days(period.until + timedelta(days=93))
    assert not MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).exists()


def test_its_interval_history_is_kept_as_its_deletion_left_it(acme):
    days_stored()
    monitor = create_monitor()
    periods = MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk)
    periods.update(since=database_clock() - timedelta(days=30))
    monitor = deleted(monitor)
    kept = list(periods.values())
    assert [period["until"] for period in kept] == [monitor.deleted_at]

    purge.purge(monitor.pk)

    assert not Monitor.all_objects.filter(pk=monitor.pk).exists()
    assert list(periods.all().values()) == kept


def test_its_targets_stay_while_its_days_do(acme, settings):
    days_stored()
    monitor = deleted(create_monitor(availability_target=Decimal("99.9")))
    versions = MonitorTargetVersion.objects.filter(monitor_id=monitor.pk)
    MonitorTargetVersion.objects.create(
        monitor_id=monitor.pk,
        effective_from=monitor.created_at.date(),
        availability_target=Decimal("99.9"),
    )

    purge.purge(monitor.pk)

    settings.PULSE_DAILY_ROLLUP_DAYS = 92
    assert monitor.deleted_at is not None
    daily.forget_days(monitor.deleted_at + timedelta(days=92))
    assert versions.count() == 1
    daily.forget_days(monitor.deleted_at + timedelta(days=93))
    assert versions.count() == 0


def test_a_live_monitor_with_its_old_name_is_untouched(due):
    live = create_monitor(name=NAME)

    purge.purge(due.pk)

    assert Monitor.objects.get(pk=live.pk).name == NAME


# --- what waits -----------------------------------------------------------------------


def test_a_monitor_whose_last_day_is_not_stored_waits(acme):
    all_rolled_until(database_clock().date() - timedelta(days=11))
    monitor = deleted(with_history(create_monitor()))
    before = everything_of(monitor)

    assert purge.purge(monitor.pk) == Waiting(purge.DAYS_NOT_STORED)

    assert everything_of(monitor) == before
    assert not PurgedMonitor.objects.filter(pk=monitor.pk).exists()


def test_a_monitor_waits_while_no_day_at_all_is_stored(acme):
    monitor = deleted(create_monitor())

    assert purge.purge(monitor.pk) == Waiting(purge.DAYS_NOT_STORED)


def test_a_monitor_deleted_before_the_horizon_does_not_wait_for_its_days(
    acme, settings
):
    settings.PULSE_DAILY_ROLLUP_DAYS = 92
    monitor = deleted(create_monitor(), days_ago=100)

    assert isinstance(purge.purge(monitor.pk), Purged)


def test_a_monitor_waits_for_a_delivery_sent_under_its_lease(due):
    notification_about(due, "sending")
    before = everything_of(due)

    assert purge.purge(due.pk) == Waiting(DELIVERIES_IN_FLIGHT)

    assert everything_of(due) == before


@pytest.mark.parametrize(
    ("status", "lease"),
    [("pending", timedelta(0)), ("sending", timedelta(seconds=-1))],
    ids=["pending", "lease passed"],
)
def test_a_delivery_not_sent_yet_is_ended_not_waited_for(due, status, lease):
    delivery = notification_about(due, status, lease)

    assert isinstance(purge.purge(due.pk), Purged)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == ("skipped", "monitor_deleted")


@pytest.mark.parametrize("status", ["failed", "skipped"])
def test_a_delivery_that_ended_unsent_does_not_hold_it(due, status):
    delivery = notification_about(due)
    Delivery.objects.filter(pk=delivery.pk).update(
        status=status, sent_at=None, reason="monitor_deleted"
    )

    assert isinstance(purge.purge(due.pk), Purged)


# --- what is not there --------------------------------------------------------------


def test_one_not_past_its_purge_after_or_restored_or_gone_is_left(acme):
    days_stored()
    not_yet = deleted(create_monitor(name="not-yet"), due=False)
    live = create_monitor(name="live")

    assert purge.purge(not_yet.pk) == Gone()
    assert purge.purge(live.pk) == Gone()
    assert purge.purge(10**9) == Gone()


def test_a_second_purge_finds_nothing(due):
    purge.purge(due.pk)

    assert purge.purge(due.pk) == Gone()


def test_due_lists_the_oldest_purge_after_first(acme):
    first, second = (deleted(create_monitor(name=n)) for n in ("a", "b"))
    Monitor.all_objects.filter(pk=second.pk).update(
        purge_after=database_clock() - timedelta(days=1)
    )
    deleted(create_monitor(name="later"), due=False)

    assert purge.due() == [second.pk, first.pk]


# --- the report ---------------------------------------------------------------------


def test_the_report_gives_the_same_figures_after_the_purge(acme):
    now = database_clock()
    team = create_team("ERP")
    monitor = alive_from(create_monitor(team=team), now - timedelta(days=20))
    for days_ago in (15, 14, 13):
        day_row(
            monitor,
            (now - timedelta(days=days_ago)).astimezone(UTC).date(),
            team,
            checks=1440,
            failures=12,
            latency_buckets={"48": 1440},
        )
    Incident.objects.create(
        monitor=monitor,
        opened_at=now - timedelta(days=14),
        resolved_at=now - timedelta(days=14) + timedelta(hours=1),
    )
    Monitor.all_objects.filter(pk=monitor.pk).update(
        deleted_at=now - timedelta(days=12, hours=12),
        purge_after=now - timedelta(minutes=1),
    )
    days_stored()
    # The incident's month, not today's: early in a month the monitor was deleted
    # before the month began, and is not in its report.
    month = f"{(now - timedelta(days=14)).astimezone(UTC):%Y-%m}"
    asked: list[dict[str, Any]] = [
        {"days": 30},
        {"month": month},
        {"days": 30, "team": team.pk},
    ]
    before = [whole_report(**each, now=now) for each in asked]

    assert isinstance(purge.purge(monitor.pk), Purged)

    after = [whole_report(**each, now=now) for each in asked]
    for was, now_is in zip(before, after, strict=True):
        assert was["organization"]["incidents"] == now_is["organization"]["incidents"]
        assert {**was["organization"], "worst_monitor": None} == {
            **now_is["organization"],
            "worst_monitor": None,
        }
        (shown,) = [m for m in now_is["monitors"] if m["id"] == monitor.pk]
        (shown_before,) = [m for m in was["monitors"] if m["id"] == monitor.pk]
        assert shown == {**shown_before, "name": None}
        assert shown["incidents"]["availability"]["count"] == 1


# --- restore ------------------------------------------------------------------------


def test_restore_after_purge_after_is_a_404_before_and_after_the_purge(due, api):
    assert api.post(f"/monitors/{due.pk}/restore/").status_code == 404

    purge.purge(due.pk)

    assert api.post(f"/monitors/{due.pk}/restore/").status_code == 404


# --- after a purge -----------------------------------------------------------------


def test_the_hourly_roll_up_right_after_a_purge_writes_nothing_of_it(due):
    purge.purge(due.pk)
    rollup.hourly()

    assert not CheckHour.objects.filter(monitor_id=due.pk).exists()
