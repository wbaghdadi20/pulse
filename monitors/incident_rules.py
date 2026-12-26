"""The incident rules: the I/O half of incident detection (ADR 0004), around the
pure incidents.decide(). No actor here: services.open_incident_by_hand checks the
caller before it opens one.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from core.db import database_clock, violated_constraint

from . import alerting, incidents, status_page, thresholds, verdict
from .errors import IncidentAlreadyOpen, MonitorNotFound
from .models import Alert, Check, CheckOutcome, Incident, Monitor
from .thresholds import Threshold


def evaluate_incidents(monitor: Monitor) -> dict[str, incidents.Action]:
    """Apply each kind's rule to the monitor's latest checks and act on the answers;
    what each rule did, by kind.

    This is the I/O half: load the recent results and the open incidents, ask
    incidents.decide() (pure) once per kind, then open or resolve in the database.
    """
    open_now = reread_window(monitor)
    if open_now is None:
        return dict.fromkeys(Incident.Kind, incidents.Action.NOTHING)
    return evaluate(
        monitor, open_now, timezone.now(), thresholds.degraded_latency(monitor)
    )


def reread_window(monitor: Monitor) -> dict[str, Incident] | None:
    """Reads the monitor's window and last restore again, which a PATCH or a
    restore may have moved while the probe ran, and returns its open incidents by
    kind: one query. None once the monitor is deleted."""
    found: dict[str, Subquery] = {}
    for kind in Incident.Kind:
        # At most one: the partial unique index uq_one_open_incident_per_kind.
        open_one = Incident.objects.filter(
            monitor=OuterRef("pk"), kind=kind, resolved_at__isnull=True
        )
        found[f"{kind}_id"] = Subquery(open_one.values("pk")[:1])
        found[f"{kind}_opened_at"] = Subquery(open_one.values("opened_at")[:1])
        found[f"{kind}_cause"] = Subquery(open_one.values("cause")[:1])
    row: Mapping[str, Any] | None = (
        Monitor.objects.filter(pk=monitor.pk)
        .values("maintenance_until", "maintenance_started_at", "restored_at")
        .annotate(**found)
        .first()
    )
    if row is None:
        return None
    monitor.maintenance_until = row["maintenance_until"]
    monitor.maintenance_started_at = row["maintenance_started_at"]
    monitor.restored_at = row["restored_at"]
    return {
        kind: Incident(
            pk=row[f"{kind}_id"],
            monitor=monitor,
            kind=kind,
            opened_at=row[f"{kind}_opened_at"],
            cause=row[f"{kind}_cause"],
        )
        for kind in Incident.Kind
        if row[f"{kind}_id"] is not None
    }


def evaluate(
    monitor: Monitor,
    open_now: dict[str, Incident],
    now: datetime,
    threshold: Threshold | None,
) -> dict[str, incidents.Action]:
    judged = [
        kind
        for kind in Incident.Kind
        if _judged(kind, monitor, open_now.get(kind), now, threshold)
    ]
    actions: dict[str, incidents.Action] = dict.fromkeys(
        Incident.Kind, incidents.Action.NOTHING
    )
    if not judged:
        return actions
    checks = Check.objects.filter(monitor=monitor).exclude(outcome=CheckOutcome.INVALID)
    if monitor.restored_at is not None:
        checks = checks.filter(checked_at__gte=monitor.restored_at)
    newest_first = checks.order_by("-checked_at", "-id").values_list(
        "outcome", "during_maintenance"
    )
    window = max(settings.PULSE_FAIL_THRESHOLD, settings.PULSE_OK_THRESHOLD)
    latest = list(newest_first[:window])[::-1]
    for kind in judged:
        actions[kind] = _apply_rule(
            kind, monitor, open_now.get(kind), latest, threshold
        )
    return actions


def _judged(
    kind: str,
    monitor: Monitor,
    current: Incident | None,
    now: datetime,
    threshold: Threshold | None,
) -> bool:
    """During a window nothing opens, and only an incident opened before it is
    judged: one opened by hand in it, a planned outage, waits for its end. Outside
    one, the latency rule opens only while a threshold is set."""
    if monitor.in_maintenance(now):
        return verdict.opened_before_window(current, monitor)
    return (
        kind == Incident.Kind.AVAILABILITY
        or current is not None
        or threshold is not None
    )


def _apply_rule(
    kind: str,
    monitor: Monitor,
    current: Incident | None,
    latest: list[tuple[str, bool]],
    threshold: Threshold | None,
) -> incidents.Action:
    if current is None:
        latest = _after_maintenance(latest)
    outcomes = [outcome for outcome, _ in latest]
    fail_threshold = settings.PULSE_FAIL_THRESHOLD
    action = incidents.decide(
        _results(kind, outcomes),
        incident_open=current is not None,
        fail_threshold=fail_threshold,
        ok_threshold=settings.PULSE_OK_THRESHOLD,
    )
    if action is incidents.Action.OPEN:
        try:
            open_incident_for(
                monitor, cause=_cause(kind, fail_threshold, threshold), kind=kind
            )
        except IncidentAlreadyOpen:
            # Another check of this monitor opened it between our read and our insert.
            return incidents.Action.NOTHING
        except MonitorNotFound:
            # Deleted since the check was saved.
            return incidents.Action.NOTHING
    elif action is incidents.Action.RESOLVE:
        assert current is not None, "decide() only resolves when incident_open=True"
        resolve_incident(current)
    return action


def _results(kind: str, outcomes: list[str]) -> list[bool]:
    if kind == Incident.Kind.LATENCY:
        return verdict.fast_answers(outcomes)
    return [verdict.passed(outcome) for outcome in outcomes]


def _cause(kind: str, checks: int, threshold: Threshold | None) -> str:
    if kind == Incident.Kind.LATENCY:
        assert threshold is not None, "the latency rule opens only with a threshold"
        return f"{checks} checks in a row slower than {threshold}"
    return f"{checks} failed checks in a row"


def _after_maintenance(latest: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """The checks after the newest one run during maintenance: after a window, an
    incident opens on N failures made after it, never with the window's last ones,
    nor with failures from before it."""
    for position in range(len(latest) - 1, -1, -1):
        _, marked = latest[position]
        if marked:
            return latest[position + 1 :]
    return latest


def open_incident_for(
    monitor: Monitor,
    cause: str = "",
    kind: str = Incident.Kind.AVAILABILITY,
    opened_at: datetime | None = None,
) -> Incident:
    """Open an incident, unless one of this kind is already open for this monitor.

    Like the name check, there is no "is one open?" query first: the partial unique
    index uq_one_open_incident_per_kind decides, so two concurrent calls can't both succeed.
    The monitor's row is locked first: a deletion either closes this incident or
    has committed, and then nothing opens. It opens on the database clock, read under
    that lock: a team move, which updates the row, is dated on the same clock, before
    or after it (docs/adr/0055).
    """
    try:
        with transaction.atomic():
            live = Monitor.objects.select_for_update(no_key=True).filter(pk=monitor.pk)
            if not live.exists():
                raise MonitorNotFound(monitor.pk)
            incident = Incident.objects.create(
                monitor=monitor,
                kind=kind,
                cause=cause,
                opened_at=opened_at or database_clock(),
            )
            alerting.queue_alert(incident, Alert.Kind.OPENED)
            status_page.invalidate()
            return incident
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_one_open_incident_per_kind":
            raise IncidentAlreadyOpen(monitor.pk, kind) from exc
        raise


def resolve_incident(incident: Incident, now: datetime | None = None) -> Incident:
    """Ends it as recovered, unless it has ended meanwhile: then nothing changes
    and no alert goes out. An incident ends once, whichever way. On the database
    clock, as it opened."""
    with transaction.atomic():
        resolved_at = now or database_clock()
        ended = Incident.objects.filter(
            pk=incident.pk, resolved_at__isnull=True
        ).update(resolved_at=resolved_at, closed_reason=Incident.ClosedReason.RECOVERED)
        if ended:
            incident.resolved_at = resolved_at
            incident.closed_reason = Incident.ClosedReason.RECOVERED
            alerting.queue_alert(incident, Alert.Kind.RESOLVED)
            status_page.invalidate()
    return incident
