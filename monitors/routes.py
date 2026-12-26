"""The organization's alert routes (docs/adr/0070): listing, making, changing and
deleting them, the one its first destination gets, and what happens to a route when
what it names is purged: it never widens by losing a filter, and never stops matching
because its destination went, so the backup is told as on the day before.

Locks: the organization, the monitor and the destination a change names, then route
rows in id order, before any delivery. A purge holds the monitor or the destination; a
deletion of a tag holds the organization, so the tags a change names need no lock."""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from django.contrib.postgres.expressions import ArraySubquery
from django.db import transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Acting, Target
from core.db import delete_at_once
from notifications.models import Destination, DestinationStatus, NoFallback, Scope
from notifications.router import Backups, RouteCounts
from orgs import members, policy
from orgs.limits import require_below
from orgs.models import Organization
from orgs.policy import Action, Actor
from orgs.tenancy import on_commit
from teams.services import given_team

from . import preview
from .errors import (
    RouteLostItsTarget,
    RouteNotFound,
    UnknownDestination,
    UnknownMonitor,
    UnknownTag,
)
from .models import (
    Alert,
    AlertRoute,
    Incident,
    Monitor,
    MonitorTag,
    RouteDisabled,
    RouteLayer,
    RouteTag,
    Severity,
    Tag,
)

log = logging.getLogger(__name__)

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


# --- the organization's routes ---------------------------------------------------


def _routes() -> QuerySet[AlertRoute]:
    return AlertRoute.objects.filter(layer=RouteLayer.ORGANIZATION)


def _takes_everything() -> Q:
    """Of an organization's route: it leaves out no alert, and its destination is
    usable."""
    return Q(
        ~Exists(RouteTag.objects.filter(route=OuterRef("pk"))),
        enabled=True,
        is_fallback=False,
        monitor=None,
        team=None,
        contact_id=None,
        incident_kind="",
        min_severity=Severity.INFO,
        destination__status=DestinationStatus.ACTIVE,
        destination__deleted_at=None,
    )


def list_routes() -> QuerySet[AlertRoute]:
    """Each with its destination, its `tag_ids` and whether it is a default, in one
    query."""
    return (
        _routes()
        .select_related("destination")
        .defer("destination__credentials_ciphertext", "destination__config")
        .annotate(
            tag_ids=ArraySubquery(
                RouteTag.objects.filter(route=OuterRef("pk"))
                .order_by("tag_id")
                .values("tag_id")
            ),
            is_default=Case(
                When(_takes_everything(), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .order_by("pk")
    )


def route_by_id(pk: int) -> AlertRoute:
    found = list_routes().filter(pk=pk).first()
    if found is None:
        raise RouteNotFound(pk)
    return found


def has_default() -> bool:
    """Whether some usable destination hears of every alert."""
    return _routes().filter(_takes_everything()).exists()


def create_route(actor: Actor, data: Mapping[str, Any]) -> AlertRoute:
    """`data` holds `destination_id` and any filter, `tag_ids` and `enabled`
    included."""
    policy.require(actor, Action.MANAGE_ROUTES)
    with transaction.atomic():
        org, actor = members.in_turn(actor, Action.MANAGE_ROUTES)
        _hold_what_is_named(data)
        fields, tag_ids = _without_tags(data)
        route = _insert(
            org,
            actor,
            AlertRoute(layer=RouteLayer.ORGANIZATION, **fields),
            tag_ids or (),
        )
    return route


def change_route(actor: Actor, pk: int, changes: Mapping[str, Any]) -> None:
    """Any of what create_route takes. One a purge switched off is enabled only with
    its `monitor_id` said again, null for every monitor."""
    policy.require(actor, Action.MANAGE_ROUTES)
    with transaction.atomic():
        _, actor = members.in_turn(actor, Action.MANAGE_ROUTES)
        _hold_what_is_named(changes)
        route = _locked_route(pk)
        before = _audited(route)
        if changes.get("enabled") and not route.enabled:
            _require_enableable(route, changes)
            route.disabled_reason = ""
        fields, tag_ids = _without_tags(changes)
        for name, value in fields.items():
            setattr(route, name, value)
        if tag_ids is not None:
            _set_tags(route, tag_ids)
        after = _audited(route)
        if after == before:
            return
        route.save(update_fields=[*fields, "disabled_reason"])
        audit.record(actor, Audited.ROUTE_UPDATED, Target.route(route), before, after)
        _log_after_commit("route_updated", route)


def delete_route(actor: Actor, pk: int) -> None:
    """The last one naming a purged destination frees its row for the next purge."""
    policy.require(actor, Action.MANAGE_ROUTES)
    with transaction.atomic():
        _, actor = members.in_turn(actor, Action.MANAGE_ROUTES)
        route = _locked_route(pk)
        _delete(route, actor)
        _log_after_commit("route_deleted", route)


def destination_created(actor: Actor, destination: Destination, first: bool) -> None:
    """The organization's first destination hears everything; a later one what
    somebody routes to it. Over the limit of routes the destination is refused with
    it: made and deleted again and again, it would add a route each time."""
    if not first:
        return
    org = members.lock_this_organization()
    _insert(
        org, actor, AlertRoute(layer=RouteLayer.ORGANIZATION, destination=destination)
    )


def _insert(
    org: Organization, actor: Actor, route: AlertRoute, tag_ids: Iterable[int] = ()
) -> AlertRoute:
    require_below(org, "max_organization_routes", _routes().count())
    route.save(force_insert=True)
    route.refresh_from_db()
    _set_tags(route, tag_ids)
    audit.record(
        actor, Audited.ROUTE_CREATED, Target.route(route), after=_audited(route)
    )
    _log_after_commit("route_created", route)
    return route


def _without_tags(data: Mapping[str, Any]) -> tuple[dict[str, Any], list[int] | None]:
    """The route's own columns, and its tags; None when they are not said."""
    fields = dict(data)
    return fields, fields.pop("tag_ids", None)


def _set_tags(route: AlertRoute, tag_ids: Iterable[int]) -> None:
    links = RouteTag.objects.filter(route=route)
    wanted, there = set(tag_ids), set(links.values_list("tag_id", flat=True))
    if gone := there - wanted:
        delete_at_once(links.filter(tag__in=gone))
    RouteTag.objects.bulk_create(
        RouteTag(route=route, tag_id=tag_id) for tag_id in sorted(wanted - there)
    )


def _hold_what_is_named(data: Mapping[str, Any]) -> None:
    """What a change names exists, and stays until the commit: a purge of the monitor
    skips it meanwhile, a deletion of the destination waits, and one of the team waits
    for the organization's lock, held here. The foreign keys alone would refuse a row
    gone meanwhile at the commit, as a 500."""
    if data.get("contact_id") is not None:
        members.require_active_member(data["contact_id"], "contact_id")
    if data.get("team_id") is not None:
        given_team(data["team_id"], "team_id")
    if tag_ids := set(data.get("tag_ids", ())):
        if Tag.objects.filter(pk__in=tag_ids).count() != len(tag_ids):
            raise UnknownTag
    if data.get("monitor_id") is not None:
        monitor = _first(
            Monitor.all_objects.raw(
                "SELECT id, deleted_at FROM monitors WHERE id = %s FOR KEY SHARE",
                [data["monitor_id"]],
            )
        )
        if monitor is None or monitor.deleted_at is not None:
            raise UnknownMonitor
    if "destination_id" in data:
        destination = _first(
            Destination.objects.raw(
                "SELECT id, scope, deleted_at FROM destinations WHERE id = %s FOR SHARE",
                [data["destination_id"]],
            )
        )
        if (
            destination is None
            or destination.scope != Scope.ORGANIZATION
            or destination.deleted_at is not None
        ):
            raise UnknownDestination


def _first[T](rows: Iterable[T]) -> T | None:
    return next(iter(rows), None)


def _locked_route(pk: int) -> AlertRoute:
    route = _routes().select_for_update(no_key=True).filter(pk=pk).first()
    if route is None:
        raise RouteNotFound(pk)
    return route


def _require_enableable(route: AlertRoute, changes: Mapping[str, Any]) -> None:
    """What it names and the request does not is judged as it is now."""
    if route.disabled_reason == RouteDisabled.TARGET_PURGED:
        if "monitor_id" not in changes:
            raise RouteLostItsTarget
    if "contact_id" not in changes and route.contact_id is not None:
        members.require_active_member(route.contact_id, "contact_id")


def _log_after_commit(action: str, route: AlertRoute) -> None:
    fields = {
        "action": action,
        "route_id": route.pk,
        "destination_id": route.destination_id,
    }
    on_commit(
        lambda: log.info(
            "%s: route %s to destination %s",
            action,
            route.pk,
            route.destination_id,
            extra=fields,
        )
    )


# --- what a purge does to a route ------------------------------------------------


def destinations_named() -> QuerySet[Any]:
    """The ids of the destinations some route sends to."""
    return AlertRoute.objects.values("destination_id")


def destinations_routed() -> QuerySet[Any]:
    """The ids of the destinations an enabled route sends to."""
    return AlertRoute.objects.filter(enabled=True).values("destination_id")


def routes_to(destination: Destination) -> RouteCounts:
    enabled = AlertRoute.objects.filter(destination=destination, enabled=True)
    return RouteCounts(
        **enabled.aggregate(
            routes=Count("pk"),
            fallback_routes=Count("pk", filter=Q(is_fallback=True)),
        )
    )


def uncovered_without(destination_id: int) -> int:
    if not destinations_routed().filter(destination_id=destination_id).exists():
        return 0
    return preview.covered_only_by(destination_id)


def openings_under_way() -> QuerySet[Any]:
    """The ids of the opening notifications of the open incidents."""
    return Alert.objects.filter(
        kind=Alert.Kind.OPENED, incident__resolved_at__isnull=True
    ).values("notification_id")


def standing_by(destination: Destination) -> QuerySet[Any]:
    """The ids of the opening notifications under way that chose it as a backup, its
    route disabled since or not: it may be enabled again."""
    return openings_under_way().filter(
        backups__contains=[{"destination": destination.pk}]
    )


def fallback_for(notification_id: int) -> Backups | None:
    """Holds the open incident, so its recovery waits and then tells whoever this
    adds."""
    incident = (
        Incident.objects.select_for_update(no_key=True, skip_locked=True, of=("self",))
        .filter(
            alerts__notification=notification_id,
            alerts__kind=Alert.Kind.OPENED,
            resolved_at__isnull=True,
        )
        .first()
    )
    if incident is None:
        return None
    chosen = incident.alerts.values_list("backups", flat=True).get(
        kind=Alert.Kind.OPENED
    )
    return _still_standing(chosen or [])


def _still_standing(chosen: list[dict[str, int]]) -> Backups:
    """Of the backups chosen at an opening, those a route still names that is enabled,
    still a fallback and still sends there. Filters are not matched again: an ordinary
    change is for the next incident."""
    pairs = {(each["route"], each["destination"]) for each in chosen}
    routes = AlertRoute.objects.filter(
        pk__in=[route for route, _ in pairs], enabled=True, is_fallback=True
    )
    named = {
        destination
        for route, destination in routes.values_list("pk", "destination_id")
        if (route, destination) in pairs
    }
    if not named:
        return Backups([], NoFallback.NO_MATCHING_ROUTE)
    usable = Destination.objects.usable().filter(pk__in=named).order_by("pk")
    ids = list(usable.values_list("pk", flat=True))
    return Backups(ids, None if ids else NoFallback.DESTINATION_NOT_USABLE)


def lock_routes_to(destination: Destination) -> None:
    _locked(AlertRoute.objects.filter(destination=destination))


def lock_routes_naming(monitor: Monitor) -> None:
    _locked(AlertRoute.objects.filter(monitor=monitor))


def destination_leaving(destination: Destination) -> int:
    """How many routes still name it: the organization's and a monitor's stay as they
    are, until somebody deletes them. A personal one goes with it."""
    theirs = AlertRoute.objects.filter(destination=destination)
    _delete_all(theirs.filter(layer=RouteLayer.PERSONAL))
    return theirs.count()


def monitor_leaving(monitor: Monitor) -> None:
    """Its own routes and its tags' links go; any other route naming it loses that
    filter, so it is disabled: enabled, it would match every monitor. The links first,
    as a tag's deletion takes them: the other way round the two deadlock."""
    delete_at_once(MonitorTag.objects.filter(monitor=monitor))
    naming = AlertRoute.objects.filter(monitor=monitor)
    _delete_all(naming.filter(layer=RouteLayer.MONITOR))
    for route in _locked(naming):
        _disable_without_monitor(route)


def _locked(routes: QuerySet[AlertRoute]) -> list[AlertRoute]:
    return list(routes.select_for_update(no_key=True).order_by("pk"))


def _disable_without_monitor(route: AlertRoute) -> None:
    before = _audited(route)
    route.monitor_id = None
    route.enabled = False
    route.disabled_reason = RouteDisabled.TARGET_PURGED
    route.save(update_fields=["monitor", "enabled", "disabled_reason"])
    audit.record(
        audit.SYSTEM,
        Audited.ROUTE_UPDATED,
        Target.route(route),
        before,
        _audited(route),
    )


def _delete_all(routes: QuerySet[AlertRoute]) -> None:
    for route in _locked(routes):
        _delete(route, audit.SYSTEM)


def _delete(route: AlertRoute, by: Acting) -> None:
    audit.record(by, Audited.ROUTE_DELETED, Target.route(route), before=_audited(route))
    delete_at_once(RouteTag.objects.filter(route=route))
    delete_at_once(AlertRoute.objects.filter(pk=route.pk))


def _audited(route: AlertRoute) -> dict[str, Any]:
    tags = RouteTag.objects.filter(route=route).order_by("tag_id")
    return {
        **{name: getattr(route, name) for name in AUDITED_FIELDS},
        "tag_ids": list(tags.values_list("tag_id", flat=True)),
    }
