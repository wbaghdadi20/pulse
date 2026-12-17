"""A deleted monitor past its purge_after, removed for good with its checks, hours,
incidents and alerts. Its daily figures stay, with what the report needs of it and
of its incidents; its notifications, deliveries and attempts stay too, stripped of
their content and never sent again (docs/adr/0059)."""

import logging
from collections import Counter
from datetime import UTC, datetime

from django.db import connection, transaction
from django.db.models import QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import ClockTimestamp, database_clock, delete_at_once
from notifications import history
from notifications.deliveries import end_unfinished
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Notification,
    Reason,
)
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


def _attempts(pk: int) -> QuerySet[DeliveryAttempt]:
    return DeliveryAttempt.objects.filter(delivery__notification__in=_notifications(pk))


type DeliveryRow = tuple[str, datetime | None]


def _delivery_rows(rows: QuerySet[Delivery]) -> list[DeliveryRow]:
    return list(rows.order_by("pk").values_list("status", "lease_expires_at"))


def _in_flight(rows: list[DeliveryRow], now: datetime) -> bool:
    """One being sent under a lease that still holds: its worker may hold the
    content."""
    return any(
        status == DeliveryStatus.SENDING and lease is not None and lease > now
        for status, lease in rows
    )


def _delivery_counts(rows: list[DeliveryRow], now: datetime) -> dict[str, int]:
    statuses = Counter(status for status, _ in rows)
    unfinished = statuses[DeliveryStatus.PENDING] + sum(
        status == DeliveryStatus.SENDING and lease is not None and lease <= now
        for status, lease in rows
    )
    return {
        "deliveries_ended": unfinished,
        "deliveries_failed": statuses[DeliveryStatus.FAILED],
        "deliveries_expired": statuses[DeliveryStatus.EXPIRED],
    }


def _waits_for(monitor: Monitor, in_flight: bool) -> str | None:
    """Why it must wait: its last days not stored yet (the report would lose them),
    or a delivery about it being sent under its lease."""
    assert monitor.deleted_at is not None
    deleted_on = monitor.deleted_at.astimezone(UTC).date()
    stored = daily.rolled_until()
    long_gone = monitor.deleted_at < daily.start_of(daily.horizon(database_clock()))
    if not long_gone and (stored is None or stored < deleted_on):
        return DAYS_NOT_STORED
    if in_flight:
        return DELIVERIES_IN_FLIGHT
    return None


def purge(pk: int) -> Outcome:
    with transaction.atomic():
        monitor = _due_rows().select_for_update(skip_locked=True).filter(pk=pk).first()
        if monitor is None:
            return Gone()
        now = database_clock()
        rows = _delivery_rows(_deliveries(pk).select_for_update(no_key=True))
        reason = _waits_for(monitor, _in_flight(rows, now))
        if reason is not None:
            return Waiting(reason)
        delivery_counts = _delivery_counts(rows, now)
        end_unfinished(_deliveries(pk), Reason.MONITOR_DELETED)
        _keep_what_the_report_reads(monitor, now)
        counts = _delete(monitor) | _strip(pk, now) | delivery_counts
        audit.record(
            audit.SYSTEM,
            Audited.MONITOR_PURGED,
            Target.monitor(monitor),
            before={
                "deleted_at": monitor.deleted_at,
                "purge_after": monitor.purge_after,
            },
            after={"purged_at": now, **counts},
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
    monitor's own DELETE, raw too, finds none left. Its notifications stay: nothing
    in them references the monitor."""
    counts = {
        "alerts": delete_at_once(Alert.objects.filter(incident__monitor=monitor)),
        "incidents": delete_at_once(Incident.objects.filter(monitor=monitor)),
        "checks": delete_at_once(Check.objects.filter(monitor=monitor)),
        "hours": delete_at_once(CheckHour.objects.filter(monitor=monitor)),
    }
    delete_at_once(Monitor.all_objects.filter(pk=monitor.pk))
    return counts


def _strip(pk: int, at: datetime) -> dict[str, int]:
    """In the delivery machine's lock order: attempts after their deliveries, which
    the purge holds."""
    return {
        "notifications_stripped": history.strip_notifications(_notifications(pk), at),
        "deliveries_stripped": history.strip_deliveries(_deliveries(pk)),
        "attempts_stripped": history.strip_attempts(_attempts(pk)),
    }


def preview(pk: int) -> Preview | None:
    monitor = _due_rows().filter(pk=pk).first()
    if monitor is None:
        return None
    assert monitor.purge_after is not None
    now = database_clock()
    rows = _delivery_rows(_deliveries(pk))
    reason = _waits_for(monitor, _in_flight(rows, now))
    return Preview(
        monitor.purge_after,
        "purge" if reason is None else f"wait: {reason}",
        {
            "alerts": Alert.objects.filter(incident__monitor_id=pk).count(),
            "incidents": Incident.objects.filter(monitor_id=pk).count(),
            "checks": Check.objects.filter(monitor_id=pk).count(),
            "hours": CheckHour.objects.filter(monitor_id=pk).count(),
            "notifications_stripped": _notifications(pk).count(),
            "deliveries_stripped": len(rows),
            "attempts_stripped": _attempts(pk).count(),
        }
        | _delivery_counts(rows, now),
    )


STEP = Step("monitor", due, purge, preview)
