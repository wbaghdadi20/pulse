"""A deleted monitor past its purge_after, removed for good with its checks, hours,
incidents, alerts and notifications. Its daily figures stay, with what the report
needs of it and of its incidents (docs/adr/0059)."""

import logging
from datetime import UTC, datetime

from django.db import connection, transaction
from django.db.models import QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import ClockTimestamp, database_clock, delete_at_once
from notifications.models import WAITING, Delivery, DeliveryAttempt, Notification
from orgs.purge import Gone, Outcome, Preview, Purged, Step, Waiting

from . import daily
from .alerting import group_key_for_monitor
from .models import (
    Alert,
    Check,
    CheckHour,
    Incident,
    IncidentClosedReason,
    Monitor,
    MonitorTeamPeriod,
    PurgedMonitor,
)

log = logging.getLogger(__name__)

DAYS_NOT_STORED = "daily figures not stored yet"
DELIVERIES_IN_FLIGHT = "deliveries in flight"

# An incident still open (only the previous release leaves one, docs/adr/0048)
# ends at the deletion; one ended without a reason recovered, as Incident.ending
# reads it.
SUMMARIES = """
INSERT INTO incident_summaries
    (id, monitor_id, kind, opened_at, resolved_at, closed_reason)
SELECT id, monitor_id, kind, opened_at,
       coalesce(resolved_at, greatest(opened_at, %(deleted_at)s)),
       CASE WHEN resolved_at IS NULL THEN %(ended)s
            ELSE coalesce(closed_reason, %(recovered)s) END
FROM incidents
WHERE monitor_id = %(monitor_id)s
"""


def _due_rows() -> QuerySet[Monitor]:
    return Monitor.all_objects.filter(
        deleted_at__isnull=False, purge_after__lte=ClockTimestamp()
    )


def due() -> list[int]:
    return list(_due_rows().order_by("purge_after", "pk").values_list("pk", flat=True))


def _notifications(pk: int) -> QuerySet[Notification]:
    return Notification.objects.filter(group_key=group_key_for_monitor(pk))


def _deliveries(pk: int) -> QuerySet[Delivery]:
    return Delivery.objects.filter(notification__in=_notifications(pk))


def _waits_for(monitor: Monitor, deliveries: list[str]) -> str | None:
    """Why it must wait: its last days not stored yet (the report would lose them),
    or a delivery about it still to be sent."""
    assert monitor.deleted_at is not None
    deleted_on = monitor.deleted_at.astimezone(UTC).date()
    stored = daily.rolled_until()
    long_gone = monitor.deleted_at < daily.start_of(daily.horizon(database_clock()))
    if not long_gone and (stored is None or stored < deleted_on):
        return DAYS_NOT_STORED
    if any(status in WAITING for status in deliveries):
        return DELIVERIES_IN_FLIGHT
    return None


def purge(pk: int) -> Outcome:
    with transaction.atomic():
        monitor = _due_rows().select_for_update(skip_locked=True).filter(pk=pk).first()
        if monitor is None:
            return Gone()
        statuses = list(
            _deliveries(pk)
            .select_for_update(of=("self",))
            .order_by("pk")
            .values_list("status", flat=True)
        )
        reason = _waits_for(monitor, statuses)
        if reason is not None:
            return Waiting(reason)
        purged_at = database_clock()
        _keep_what_the_report_reads(monitor, purged_at)
        counts = _delete(monitor)
        audit.record(
            audit.SYSTEM,
            Audited.MONITOR_PURGED,
            Target.monitor(monitor),
            before={
                "deleted_at": monitor.deleted_at,
                "purge_after": monitor.purge_after,
            },
            after={"purged_at": purged_at, **counts},
        )
    return Purged(counts)


def _keep_what_the_report_reads(monitor: Monitor, purged_at: datetime) -> None:
    assert monitor.deleted_at is not None and monitor.purge_after is not None
    still_open = Incident.objects.filter(monitor=monitor, resolved_at__isnull=True)
    if opened := list(still_open.values_list("pk", flat=True)):
        log.warning(
            "monitor %d purged with incidents %s still open: summarized as ended "
            "at its deletion",
            monitor.pk,
            opened,
        )
    with connection.cursor() as cursor:
        cursor.execute(
            SUMMARIES,
            {
                "deleted_at": monitor.deleted_at,
                "ended": IncidentClosedReason.MONITOR_DELETED.value,
                "recovered": IncidentClosedReason.RECOVERED.value,
                "monitor_id": monitor.pk,
            },
        )
    PurgedMonitor.objects.create(
        id=monitor.pk,
        team_id=monitor.team_id,
        deleted_at=monitor.deleted_at,
        purge_after=monitor.purge_after,
        purged_at=purged_at,
    )
    MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk, until__isnull=True).update(
        until=ClockTimestamp()
    )


def _delete(monitor: Monitor) -> dict[str, int]:
    """Children first: nothing else references these rows (docs/adr/0059), so the
    monitor's own DELETE, raw too, finds none left."""
    notifications = _notifications(monitor.pk)
    counts = {
        "alerts": delete_at_once(Alert.objects.filter(incident__monitor=monitor)),
        "attempts": delete_at_once(
            DeliveryAttempt.objects.filter(delivery__notification__in=notifications)
        ),
        "deliveries": delete_at_once(
            Delivery.objects.filter(notification__in=notifications)
        ),
        "notifications": delete_at_once(notifications),
        "incidents": delete_at_once(Incident.objects.filter(monitor=monitor)),
        "checks": delete_at_once(Check.objects.filter(monitor=monitor)),
        "hours": delete_at_once(CheckHour.objects.filter(monitor=monitor)),
    }
    delete_at_once(Monitor.all_objects.filter(pk=monitor.pk))
    return counts


def preview(pk: int) -> Preview | None:
    monitor = _due_rows().filter(pk=pk).first()
    if monitor is None:
        return None
    assert monitor.purge_after is not None
    reason = _waits_for(monitor, list(_deliveries(pk).values_list("status", flat=True)))
    return Preview(
        monitor.purge_after,
        "purge" if reason is None else f"wait: {reason}",
        {
            "alerts": Alert.objects.filter(incident__monitor_id=pk).count(),
            "attempts": DeliveryAttempt.objects.filter(
                delivery__in=_deliveries(pk)
            ).count(),
            "deliveries": _deliveries(pk).count(),
            "notifications": _notifications(pk).count(),
            "incidents": Incident.objects.filter(monitor_id=pk).count(),
            "checks": Check.objects.filter(monitor_id=pk).count(),
            "hours": CheckHour.objects.filter(monitor_id=pk).count(),
        },
    )


STEP = Step("monitor", due, purge, preview)
