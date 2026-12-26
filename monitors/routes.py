"""What happens to an alert route when what it names is purged (docs/adr/0070): never
left silently dead, and never widened by losing a filter. Called in the purge's
transaction, which holds the monitor or the destination; route rows are locked after
those, in id order, and before any delivery."""

from typing import Any

from django.db.models import QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import delete_at_once
from notifications.models import Destination

from .models import AlertRoute, Monitor, MonitorTag, RouteDisabled, RouteLayer, RouteTag

AUDITED_FIELDS = (
    "layer",
    "destination_id",
    "is_fallback",
    "monitor_id",
    "team_id",
    "contact_id",
    "incident_kind",
    "min_severity",
    "enabled",
    "disabled_reason",
)


def destinations_named() -> QuerySet[Any]:
    """The ids of the destinations some route sends to."""
    return AlertRoute.objects.values("destination_id")


def lock_routes_to(destination: Destination) -> None:
    _locked(AlertRoute.objects.filter(destination=destination))


def lock_routes_naming(monitor: Monitor) -> None:
    _locked(AlertRoute.objects.filter(monitor=monitor))


def destination_leaving(destination: Destination) -> int:
    """How many routes still name it: the organization's, disabled, until an admin
    deletes them. A personal or a monitor's one goes with it."""
    theirs = AlertRoute.objects.filter(destination=destination)
    _delete(theirs.exclude(layer=RouteLayer.ORGANIZATION))
    kept = _locked(theirs)
    for route in kept:
        _disable(route)
    return len(kept)


def monitor_leaving(monitor: Monitor) -> None:
    """Its own routes and its tags' links go; any other route naming it loses that
    filter, so it is disabled: enabled, it would match every monitor."""
    naming = AlertRoute.objects.filter(monitor=monitor)
    _delete(naming.filter(layer=RouteLayer.MONITOR))
    for route in _locked(naming):
        _disable(route, monitor_id=None)
    delete_at_once(MonitorTag.objects.filter(monitor=monitor))


def _locked(routes: QuerySet[AlertRoute]) -> list[AlertRoute]:
    return list(routes.select_for_update(no_key=True).order_by("pk"))


def _disable(route: AlertRoute, **lost: None) -> None:
    before = _audited(route)
    for name, value in lost.items():
        setattr(route, name, value)
    route.enabled = False
    route.disabled_reason = RouteDisabled.TARGET_PURGED
    route.save(update_fields=["enabled", "disabled_reason", *lost])
    audit.record(
        audit.SYSTEM,
        Audited.ROUTE_UPDATED,
        Target.route(route),
        before,
        _audited(route),
    )


def _delete(routes: QuerySet[AlertRoute]) -> None:
    for route in _locked(routes):
        audit.record(
            audit.SYSTEM,
            Audited.ROUTE_DELETED,
            Target.route(route),
            before=_audited(route),
        )
        delete_at_once(RouteTag.objects.filter(route=route))
        delete_at_once(AlertRoute.objects.filter(pk=route.pk))


def _audited(route: AlertRoute) -> dict[str, Any]:
    return {name: getattr(route, name) for name in AUDITED_FIELDS}
