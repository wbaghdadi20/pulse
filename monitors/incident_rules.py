"""The incident rules: the I/O half of incident detection (ADR 0004), around the
pure incidents.decide(). No actor here: services.open_incident_by_hand checks the
caller before it opens one.
"""

import operator
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import takewhile
from typing import Any, NamedTuple

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from core.db import database_clock, violated_constraint

from . import alerting, incidents, state, status_page, thresholds, verdict
from .errors import IncidentAlreadyOpen, MonitorNotFound
from .incidents import Pattern, Rule
from .models import Alert, Check, CheckOutcome, Incident, Monitor
from .thresholds import Threshold


@dataclass(frozen=True)
class Standing:
    """A monitor's incidents as a check is judged, by kind: the open one, and when the
    latest ended one ended."""

    open_now: Mapping[str, Incident]
    last_ended: Mapping[str, datetime]


class Judged(NamedTuple):
    """What the rules read of a check."""

    outcome: str
    during_maintenance: bool
    checked_at: datetime
    latency_ms: int
    error_type: str | None
    status_code: int | None


@dataclass(frozen=True)
class Evidence:
    """What an incident opened on and what will end it: columns of `incidents`."""

    cause: str
    pattern: str
    recovery_passes: int
    first_failed_at: datetime
    error_type: str | None
    status_code: int | None
    fail_threshold: int
    interval_s: int


def evaluate_incidents(monitor: Monitor) -> dict[str, incidents.Action]:
    """Apply each kind's rule to the monitor's latest checks and act on the answers;
    what each rule did, by kind.

    This is the I/O half: load the recent results and the incidents, ask incidents.py
    (pure) once per kind, then open or resolve in the database.
    """
    standing = reread_window(monitor)
    if standing is None:
        return dict.fromkeys(Incident.Kind, incidents.Action.NOTHING)
    return evaluate(
        monitor, standing, timezone.now(), thresholds.degraded_latency(monitor)
    )


def reread_window(monitor: Monitor) -> Standing | None:
    """Reads the monitor's window, last restore and interval again, which a PATCH or a
    restore may have moved while the probe ran, and returns its incidents: one query.
    None once the monitor is deleted."""
    found: dict[str, Subquery] = {}
    for kind in Incident.Kind:
        of_kind = Incident.objects.filter(monitor=OuterRef("pk"), kind=kind)
        # At most one: the partial unique index uq_one_open_incident_per_kind.
        open_one = of_kind.filter(resolved_at__isnull=True)
        found[f"{kind}_id"] = Subquery(open_one.values("pk")[:1])
        found[f"{kind}_opened_at"] = Subquery(open_one.values("opened_at")[:1])
        found[f"{kind}_cause"] = Subquery(open_one.values("cause")[:1])
        found[f"{kind}_severity"] = Subquery(open_one.values("severity")[:1])
        found[f"{kind}_passes"] = Subquery(open_one.values("recovery_passes")[:1])
        found[f"{kind}_ended_at"] = Subquery(
            of_kind.filter(resolved_at__isnull=False)
            .order_by("-resolved_at")
            .values("resolved_at")[:1]
        )
    row: Mapping[str, Any] | None = (
        Monitor.objects.filter(pk=monitor.pk)
        .values(
            "maintenance_until", "maintenance_started_at", "restored_at", "interval_s"
        )
        .annotate(**found)
        .first()
    )
    if row is None:
        return None
    monitor.maintenance_until = row["maintenance_until"]
    monitor.maintenance_started_at = row["maintenance_started_at"]
    monitor.restored_at = row["restored_at"]
    monitor.interval_s = row["interval_s"]
    return Standing(
        open_now={
            kind: Incident(
                pk=row[f"{kind}_id"],
                monitor=monitor,
                kind=kind,
                opened_at=row[f"{kind}_opened_at"],
                cause=row[f"{kind}_cause"],
                severity=row[f"{kind}_severity"],
                recovery_passes=row[f"{kind}_passes"],
            )
            for kind in Incident.Kind
            if row[f"{kind}_id"] is not None
        },
        last_ended={
            kind: row[f"{kind}_ended_at"]
            for kind in Incident.Kind
            if row[f"{kind}_ended_at"] is not None
        },
    )


def evaluate(
    monitor: Monitor,
    standing: Standing,
    now: datetime,
    threshold: Threshold | None,
) -> dict[str, incidents.Action]:
    actions: dict[str, incidents.Action] = dict.fromkeys(
        Incident.Kind, incidents.Action.NOTHING
    )
    judged = [
        kind
        for kind in Incident.Kind
        if _judged(kind, monitor, standing.open_now.get(kind), now, threshold)
    ]
    if not judged:
        return actions
    rule = incidents.rule_for(
        monitor.interval_s,
        settings.PULSE_RAW_CHECK_DAYS,
        settings.PULSE_FAIL_THRESHOLD,
        settings.PULSE_OK_THRESHOLD,
    )
    latest = _latest_checks(
        monitor,
        max(
            rule.window,
            *(
                _passes_to_end(open_one, rule)
                for open_one in standing.open_now.values()
            ),
            rule.ok_threshold,
        ),
    )
    if not latest:
        return actions
    for kind in judged:
        current = standing.open_now.get(kind)
        if current is not None:
            actions[kind] = _end(kind, monitor, current, latest, rule)
        else:
            ended_at = standing.last_ended.get(kind)
            found = _evidence(kind, monitor, latest, ended_at, rule, threshold)
            actions[kind] = _open(kind, monitor, found)
    return actions


def _latest_checks(
    monitor: Monitor, count: int, *left_out: CheckOutcome
) -> list[Judged]:
    """The newest `count` checks that judged something, oldest first."""
    checks = Check.objects.filter(monitor=monitor).exclude(
        outcome__in=[CheckOutcome.INVALID, *left_out]
    )
    if monitor.restored_at is not None:
        checks = checks.filter(checked_at__gte=monitor.restored_at)
    newest_first = checks.order_by("-checked_at", "-id").values_list(*Judged._fields)
    return [Judged(*row) for row in newest_first[:count]][::-1]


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


def _passes_to_end(incident: Incident, rule: Rule) -> int:
    # Null: the previous release opened it, and ends every incident after M.
    return incident.recovery_passes or rule.ok_threshold


def _end(
    kind: str, monitor: Monitor, current: Incident, latest: list[Judged], rule: Rule
) -> incidents.Action:
    passes = _passes_to_end(current, rule)
    telling = _telling(kind, latest)
    failed_among_them = len(telling) < min(passes, len(latest))
    if failed_among_them and _telling(kind, latest[-1:]):
        telling = _latest_checks(monitor, passes, CheckOutcome.DOWN)
    action = incidents.decide(
        _results(kind, _kept(telling, latest[-1], current.opened_at)),
        incident_open=True,
        fail_threshold=rule.fail_threshold,
        ok_threshold=passes,
    )
    if action is incidents.Action.RESOLVE:
        resolve_incident(current)
    return action


def _open(kind: str, monitor: Monitor, found: Evidence | None) -> incidents.Action:
    if found is None:
        return incidents.Action.NOTHING
    try:
        open_incident_for(monitor, kind=kind, evidence=found)
    except IncidentAlreadyOpen:
        # Another check of this monitor opened it between our read and our insert.
        return incidents.Action.NOTHING
    except MonitorNotFound:
        # Deleted since the check was saved.
        return incidents.Action.NOTHING
    return incidents.Action.OPEN


def _evidence(
    kind: str,
    monitor: Monitor,
    latest: list[Judged],
    ended_at: datetime | None,
    rule: Rule,
    threshold: Threshold | None,
) -> Evidence | None:
    """Why an incident of this kind opens now, None if none does."""
    window = _kept(latest[-rule.window :], latest[-1])
    repeat = ended_at is not None and any(c.checked_at <= ended_at for c in window)
    since = _after_maintenance(
        [c for c in window if ended_at is None or c.checked_at > ended_at]
    )
    run = _telling(kind, since[-max(rule.fail_threshold, rule.ok_threshold) :])
    recent = _telling(kind, _after_the_last_gap(since, state.freshness_limit(monitor)))
    run_passed = _results_to_open(kind, run, threshold)
    recent_passed = _results_to_open(kind, recent, threshold)
    pattern = incidents.opening(run_passed, recent_passed, repeat, rule)
    if pattern is None:
        return None
    if pattern is Pattern.INTERMITTENT:
        failed = [c for c, ok in zip(recent, recent_passed, strict=True) if not ok]
        needed = rule.share
        cause = _share_cause(kind, len(failed), len(recent), threshold)
    else:
        in_a_row = len(list(takewhile(operator.not_, reversed(run_passed))))
        failed = run[-in_a_row:]
        needed = rule.fail_threshold
        cause = _run_cause(kind, needed, threshold)
    return Evidence(
        cause=cause,
        pattern=pattern.value,
        recovery_passes=rule.passes(pattern),
        first_failed_at=failed[0].checked_at,
        error_type=failed[-1].error_type,
        status_code=failed[-1].status_code,
        fail_threshold=needed,
        interval_s=monitor.interval_s,
    )


def _kept(
    checks: list[Judged], newest: Judged, opened_at: datetime | None = None
) -> list[Judged]:
    """Without the checks the hourly prune may have deleted, or not yet: the answer is
    the same whenever it last ran. It leaves those made since `opened_at` that can end
    an open incident."""
    since = newest.checked_at - timedelta(days=settings.PULSE_RAW_CHECK_DAYS)
    if opened_at is not None:
        since = min(since, opened_at)
    return [c for c in checks if c.checked_at >= since]


def _telling(kind: str, checks: list[Judged]) -> list[Judged]:
    """The checks that say something for this kind: a failed one says nothing about
    speed."""
    if kind == Incident.Kind.LATENCY:
        return [c for c in checks if verdict.passed(c.outcome)]
    return checks


def _results(kind: str, checks: list[Judged]) -> list[bool]:
    outcomes = [c.outcome for c in checks]
    if kind == Incident.Kind.LATENCY:
        return verdict.fast_answers(outcomes)
    return [verdict.passed(outcome) for outcome in outcomes]


def _results_to_open(
    kind: str, checks: list[Judged], threshold: Threshold | None
) -> list[bool]:
    """An answer is slow only if it was judged slow and is over the threshold in force,
    which the cause names."""
    results = _results(kind, checks)
    if kind != Incident.Kind.LATENCY:
        return results
    limit = _crossed(threshold).ms
    return [
        fast or c.latency_ms <= limit for c, fast in zip(checks, results, strict=True)
    ]


def _run_cause(kind: str, checks: int, threshold: Threshold | None) -> str:
    if kind == Incident.Kind.LATENCY:
        return f"{checks} checks in a row slower than {_crossed(threshold)}"
    return f"{checks} failed checks in a row"


def _share_cause(
    kind: str, failed: int, checks: int, threshold: Threshold | None
) -> str:
    if kind == Incident.Kind.LATENCY:
        return (
            f"{failed} of the last {checks} answers slower than {_crossed(threshold)}"
        )
    return f"{failed} of the last {checks} checks failed"


def _crossed(threshold: Threshold | None) -> Threshold:
    assert threshold is not None, "the latency rule opens only with a threshold"
    return threshold


def _after_maintenance(checks: list[Judged]) -> list[Judged]:
    """The checks after the newest one run during maintenance: after a window, an
    incident opens on failures made after it, never with the window's last ones,
    nor with failures from before it."""
    for position in range(len(checks) - 1, -1, -1):
        if checks[position].during_maintenance:
            return checks[position + 1 :]
    return checks


def _after_the_last_gap(checks: list[Judged], limit: timedelta) -> list[Judged]:
    for position in range(len(checks) - 1, 0, -1):
        if checks[position].checked_at - checks[position - 1].checked_at > limit:
            return checks[position:]
    return checks


def open_incident_for(
    monitor: Monitor,
    cause: str = "",
    kind: str = Incident.Kind.AVAILABILITY,
    opened_at: datetime | None = None,
    evidence: Evidence | None = None,
) -> Incident:
    """Open an incident, unless one of this kind is already open for this monitor.
    `evidence` comes from the rules, with its own cause; without it, an incident a
    person opens, which ends after M passes in a row.

    Like the name check, there is no "is one open?" query first: the partial unique
    index uq_one_open_incident_per_kind decides, so two concurrent calls can't both succeed.
    The monitor's row is locked first: a deletion either closes this incident or
    has committed, and then nothing opens. It opens on the database clock, read under
    that lock: a team move, which updates the row, is dated on the same clock, before
    or after it (docs/adr/0055). Its severity and its routes are read from the locked
    row too: `monitor` may have changed since the caller read it.
    """
    columns: dict[str, Any] = (
        {"cause": cause, "recovery_passes": settings.PULSE_OK_THRESHOLD}
        if evidence is None
        else asdict(evidence)
    )
    try:
        with transaction.atomic():
            live = Monitor.objects.select_for_update(no_key=True).filter(pk=monitor.pk)
            locked = live.first()
            if locked is None:
                raise MonitorNotFound(monitor.pk)
            incident = Incident.objects.create(
                monitor=locked,
                kind=kind,
                severity=locked.severity,
                opened_at=opened_at or database_clock(),
                **columns,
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
    clock, as it opened, read once the row is held: it never ends before what it
    waited for."""
    with transaction.atomic():
        still_open = Incident.objects.filter(pk=incident.pk, resolved_at__isnull=True)
        if still_open.select_for_update(no_key=True).first() is None:
            return incident
        incident.resolved_at = now or database_clock()
        incident.closed_reason = Incident.ClosedReason.RECOVERED
        still_open.update(
            resolved_at=incident.resolved_at, closed_reason=incident.closed_reason
        )
        alerting.queue_alert(incident, Alert.Kind.RESOLVED)
        status_page.invalidate()
    return incident
