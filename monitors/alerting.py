"""Alerts: one per incident event, recorded once, sent through notifications to each
destination (docs/adr/0054).

queue_alert() records the event and makes its notification in the caller's
transaction; the delivery machine sends it. render() words it again before each
attempt, from the incident as it is then.
"""

import logging
from datetime import datetime, timedelta
from typing import Any

from django.db import IntegrityError, transaction

from apikeys.models import ApiKey
from core import logs
from core.db import violated_constraint
from core.mail import one_line
from core.shown_urls import shown_url
from notifications import services as notifications
from notifications.deliveries import skip_pending
from notifications.messages import Message, from_payload
from notifications.models import Delivery, NoFallback, Notification, Reason
from notifications.router import Backups
from orgs import schemas, tenancy
from orgs.models import Membership, Organization
from orgs.policy import Actor
from teams.models import Team

from . import routing
from .models import (
    Alert,
    Incident,
    IncidentClosedReason,
    IncidentKind,
    Monitor,
    NotRouted,
    Severity,
)

log = logging.getLogger(__name__)

KINDS = tuple(f"incident.{kind}" for kind in Alert.Kind.values)


def queue_alert(
    incident: Incident, kind: str, *, actor: Actor | None = None
) -> Alert | None:
    """Record this event and make its notification, in the caller's transaction.
    None if already recorded. `actor`: who deleted the monitor, for a "closed"."""
    try:
        with transaction.atomic():
            alert = Alert.objects.create(incident=incident, kind=kind)
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_alert_incident_kind":
            return None
        raise
    notify_alert(alert, closed_by=None if actor is None else _named(actor))
    return alert


def group_key_for_monitor(monitor_id: int) -> str:
    """The group of every alert about this monitor; stored, and read by the deletion
    and the purge."""
    return f"monitor:{monitor_id}"


def notify_alert(alert: Alert, *, closed_by: str | None = None) -> Notification:
    """The alert's notification: an opening to every routed destination, an ending to
    each destination told the opening. A repeat finds the one made before, and keeps
    what it decided."""
    incident = alert.incident
    payload: dict[str, Any] = {"body": payload_for(alert)}
    if closed_by is not None:
        payload["closed_by"] = closed_by
    common: dict[str, Any] = {
        "kind": f"incident.{alert.kind}",
        "payload": payload,
        "dedup_key": f"alert:{alert.pk}",
        "ordering_key": f"incident:{incident.pk}",
        "group_key": group_key_for_monitor(incident.monitor_id),
    }
    if alert.kind == Alert.Kind.OPENED:
        decision = _routed(alert)
        alert.routing_reason = decision.reason
        alert.backups = [
            {"route": match.route_id, "destination": match.destination_id}
            for match in decision.standby
        ]
        notification = notifications.notify(
            **common,
            destination_ids=[m.destination_id for m in decision.told if not m.fallback],
            fallback=_in_place_of_primaries(decision),
            sequence=1,
            closes=False,
            occurred_at=incident.opened_at,
        )
    else:
        notification = notifications.notify_ending(
            **common, sequence=2, occurred_at=incident.resolved_at or alert.created_at
        )
    alert.notification = notification
    decided = Alert.objects.filter(pk=alert.pk, notification=None).update(
        notification=notification,
        routing_reason=alert.routing_reason,
        backups=alert.backups,
    )
    if not decided:
        alert.refresh_from_db()
    return notification


def _in_place_of_primaries(decision: routing.Decision) -> Backups | None:
    """The backups an opening is told to at once, when its primaries are all off or an
    override has none; None when it has primaries to try first, or a filter left it
    out."""
    if decision.reason in (None, NotRouted.NO_MATCHING_ROUTE):
        return None
    ids = [match.destination_id for match in decision.told if match.fallback]
    if ids:
        return Backups(ids, None)
    # None is told now, so each one that matches stands by: it is not usable.
    return Backups(
        [],
        NoFallback.DESTINATION_NOT_USABLE
        if decision.standby
        else NoFallback.NO_MATCHING_ROUTE,
    )


def _routed(opening: Alert) -> routing.Decision:
    """Who its incident is routed to. None of the organization's or the monitor's
    destinations is not a fault, but is said."""
    incident = opening.incident
    event = routing.event_of(incident)
    decision = routing.Routes.for_events([event]).decide(event)
    if not decision.covered:
        reason = decision.reason
        assert reason is not None
        tenancy.on_commit(
            lambda: log.info(
                "alert_not_routed: alert %d, %s",
                opening.pk,
                reason,
                extra={
                    "alert_id": opening.pk,
                    "monitor_id": incident.monitor_id,
                    "reason": reason.value,
                },
            )
        )
    return decision


def close_alerts_of_deleted(
    monitor: Monitor, closed: list[Incident], actor: Actor
) -> list[Alert]:
    """Called with the monitor and its incidents locked. Its openings not yet sent
    are skipped; each closed incident gets a "closed", owed to every destination
    told its opening (docs/adr/0048, 0054)."""
    skipped = skip_pending(
        Delivery.objects.filter(
            notification__group_key=group_key_for_monitor(monitor.pk),
            notification__closes=False,
        ),
        Reason.MONITOR_DELETED,
    )
    if skipped:
        tenancy.on_commit(
            lambda: log.info(
                "deliveries %s skipped: monitor_deleted",
                skipped,
                extra={"monitor_id": monitor.pk},
            )
        )
    return [
        alert
        for incident in closed
        if (alert := queue_alert(incident, Alert.Kind.CLOSED, actor=actor)) is not None
    ]


def _named(actor: Actor) -> str:
    """Who acted, as a "closed" message says it: the account's email, or the key."""
    if actor.key_id is not None:
        prefix = ApiKey.objects.filter(pk=actor.key_id).values_list("prefix", flat=True)
        return f"API key {prefix.get()}"
    assert actor.membership_id is not None
    email = (
        Membership.objects.filter(pk=actor.membership_id)
        .values_list("user__email", flat=True)
        .first()
    )
    return email or "a former member"


def payload_for(alert: Alert) -> dict[str, Any]:
    """Alert ids are counted per organization: a receiver tells alerts apart by
    organization_id and alert_id together."""
    schema = tenancy.current_schema()
    served = logs.organization.get()
    if served is not None and served.schema_name != schema:
        raise RuntimeError(f"working for {served.schema_name} in {schema}")
    org = Organization.objects.only("public_id", "slug").get(
        pk=schemas.organization_id_of(schema)
    )
    incident = alert.incident
    resolved_at = incident.resolved_at
    downtime = (
        None
        if resolved_at is None or incident.ending != IncidentClosedReason.RECOVERED
        else int((resolved_at - incident.opened_at).total_seconds())
    )
    return {
        "organization_id": str(org.public_id),
        "organization": org.slug,
        "alert_id": alert.pk,
        "event": f"incident.{alert.kind}",
        "monitor": incident.monitor.name,
        "monitor_id": incident.monitor_id,
        "team": _team_now(incident),
        "incident_id": incident.pk,
        "incident_kind": incident.kind,
        "severity": Severity(incident.severity).name.lower(),
        "cause": incident.cause,
        "opened_at": incident.opened_at.isoformat(),
        "resolved_at": None if resolved_at is None else resolved_at.isoformat(),
        "downtime_seconds": downtime,
        "closed_reason": incident.ending,
    }


def _team_now(incident: Incident) -> dict[str, Any] | None:
    """Read again: `incident.monitor` may have moved since the caller read it. At an
    opening the monitor is locked, so it is the team its routes matched."""
    team = Team.objects.filter(monitors=incident.monitor_id).first()
    return None if team is None else {"id": team.pk, "name": team.name}


# --- what each attempt says -------------------------------------------------------------


def render(notification: Notification, now: datetime) -> Message:
    """An incident's message as it stands at this attempt: an opening sent after its
    incident ended says how it ended. The webhook's body is the stored payload and
    the incident's state now."""
    body = notification.payload["body"]
    incident = (
        Incident.objects.select_related("monitor")
        .filter(pk=body["incident_id"])
        .first()
    )
    if incident is None:  # its organization is being deleted
        return from_payload(notification, now)
    state = _state(incident)
    event = notification.kind.removeprefix("incident.")
    slug = one_line(body["organization"])
    name = one_line(incident.monitor.name)
    line = _line(event, state, slug, name, incident, notification.payload)
    return Message(
        body=body | {"incident_state": state},
        line=line,
        subject=f"[Pulse] {slug}: {name} {_headline(event, state, incident)}",
        text="\n".join([line, "", *_facts(slug, incident)]),
    )


def _state(incident: Incident) -> str:
    ending = incident.ending
    if ending is None:
        return "open"
    return "closed" if ending == IncidentClosedReason.MONITOR_DELETED else "resolved"


def _bad(incident: Incident) -> str:
    return "is slow" if incident.kind == IncidentKind.LATENCY else "is down"


def _headline(event: str, state: str, incident: Incident) -> str:
    if event == "closed" or state == "closed":
        return "monitoring removed"
    if state == "resolved":
        return (
            "is back to normal"
            if incident.kind == IncidentKind.LATENCY
            else "is up again"
        )
    return _bad(incident)


def _line(
    event: str,
    state: str,
    slug: str,
    name: str,
    incident: Incident,
    payload: dict[str, Any],
) -> str:
    number = f"Incident {incident.pk}."
    if event == "closed":
        by = payload.get("closed_by")
        deleted = f"was deleted by {one_line(by)}" if by else "was deleted"
        return f"[{slug}] closed: monitor {name} {deleted}. {number}"
    if state == "closed":
        return f"[{slug}] {name}: incident {incident.pk} closed, monitor deleted."
    if state == "resolved":
        assert incident.resolved_at is not None
        minutes = _minutes(incident.resolved_at - incident.opened_at)
        if event == "resolved":
            return f"[{slug}] {name} {_headline(event, state, incident)} after {minutes} min. {number}"
        was = "was slow" if incident.kind == IncidentKind.LATENCY else "was down"
        return (
            f"[{slug}] {name} {was} from {_hhmm(incident.opened_at)} to "
            f"{_hhmm(incident.resolved_at)} UTC, recovered at "
            f"{_hhmm(incident.resolved_at)}. {number}"
        )
    cause = f": {one_line(incident.cause)}" if incident.cause else ""
    return (
        f"[{slug}] {name} {_bad(incident)}{cause}. Incident {incident.pk}, since "
        f"{_hhmm(incident.opened_at)} UTC."
    )


def _facts(slug: str, incident: Incident) -> list[str]:
    facts = [
        f"Organization: {slug}",
        f"Monitor: {one_line(incident.monitor.name)}",
        f"URL: {shown_url(incident.monitor.url)}",
        f"Incident: {incident.pk} ({incident.kind})",
    ]
    if incident.cause:
        facts.append(f"Cause: {one_line(incident.cause)}")
    facts.append(f"Opened: {_when(incident.opened_at)}")
    if incident.resolved_at is not None:
        facts.append(f"Ended: {_when(incident.resolved_at)}")
        if incident.ending == IncidentClosedReason.RECOVERED:
            facts.append(
                f"Lasted: {_minutes(incident.resolved_at - incident.opened_at)} min"
            )
    return facts


def _hhmm(when: datetime) -> str:
    return when.strftime("%H:%M")


def _when(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC")


def _minutes(delta: timedelta) -> int:
    return max(1, round(delta.total_seconds() / 60))
