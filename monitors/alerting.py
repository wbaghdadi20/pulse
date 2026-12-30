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
from notifications.messages import LATE_AFTER, Message, from_payload
from notifications.models import Delivery, Notification, Reason
from orgs import schemas, tenancy
from orgs.models import Membership, Organization
from orgs.policy import Actor

from . import routing
from .models import Alert, Incident, IncidentClosedReason, IncidentKind, Monitor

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
    each destination told the opening. A repeat finds the one made before."""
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
        destination_ids = routing.destinations_for(incident)
        if not destination_ids and alert.notification_id is None:
            _warn_not_routed(alert)
        notification = notifications.notify(
            **common,
            destination_ids=destination_ids,
            sequence=1,
            closes=False,
            occurred_at=incident.opened_at,
        )
    else:
        notification = notifications.notify_ending(
            **common, sequence=2, occurred_at=incident.resolved_at or alert.created_at
        )
    Alert.objects.filter(pk=alert.pk).update(notification=notification)
    alert.notification = notification
    return notification


def _warn_not_routed(opening: Alert) -> None:
    fields = {
        "alert_id": opening.pk,
        "incident_id": opening.incident_id,
        "monitor_id": opening.incident.monitor_id,
        "reason": "no_active_destination",
    }
    tenancy.on_commit(
        lambda: log.warning(
            "alert_not_routed: alert %d, no_active_destination",
            opening.pk,
            extra=fields,
        )
    )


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
    person = (
        Membership.objects.select_related("user", "former_user")
        .get(pk=actor.membership_id)
        .person
    )
    return "a former member" if person is None else person.email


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
        "incident_id": incident.pk,
        "incident_kind": incident.kind,
        "cause": incident.cause,
        "opened_at": incident.opened_at.isoformat(),
        "resolved_at": None if resolved_at is None else resolved_at.isoformat(),
        "downtime_seconds": downtime,
        "closed_reason": incident.ending,
    }


# --- what each attempt says -------------------------------------------------------------


def render(notification: Notification, now: datetime) -> Message:
    """An incident's message as it stands at this attempt: an opening sent after its
    incident ended says how it ended. The webhook's fields are the stored payload and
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
    late = now - notification.occurred_at > LATE_AFTER
    if state == "resolved" and (late or event != "resolved"):
        headline, line = _past(event, slug, name, incident, now)
    else:
        headline = _headline(event, state, incident)
        line = _line(event, state, slug, name, incident, notification.payload)
    return Message(
        # No fallback destination exists yet (docs/adr/0054).
        body=body | {"incident_state": state, "fallback": False},
        line=line,
        subject=f"[Pulse] {slug}: {name} {headline}",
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


def _past(
    event: str, slug: str, name: str, incident: Incident, now: datetime
) -> tuple[str, str]:
    """The headline and the line of a late message about an incident that is over: its
    times and nothing of the present, since the monitor may be down again by now."""
    assert incident.resolved_at is not None
    began, ended = incident.opened_at, incident.resolved_at
    said = _hhmm if began.date() == ended.date() == now.date() else _day_hhmm
    slow = incident.kind == IncidentKind.LATENCY
    was = f"was {'slow' if slow else 'down'} from {said(began)} to {said(ended)} UTC"
    lasted = f"({_minutes(ended - began)} min)"
    if event != "resolved":
        return was, f"[{slug}] {name} {was} {lasted}. Incident {incident.pk} is over."
    back = f"{'was back to normal' if slow else 'recovered'} at {said(ended)} UTC"
    return back, (f"[{slug}] {name} {back}. It {was} {lasted}. Incident {incident.pk}.")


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
        return f"[{slug}] {name} {_headline(event, state, incident)} after {minutes} min. {number}"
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


def _day_hhmm(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M")


def _when(when: datetime) -> str:
    return f"{_day_hhmm(when)} UTC"


def _minutes(delta: timedelta) -> int:
    return max(1, round(delta.total_seconds() / 60))
