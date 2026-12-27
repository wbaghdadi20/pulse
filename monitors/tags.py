"""The organization's tags, labels on monitors that alert routes filter on
(docs/adr/0070): making, renaming and deleting them, and putting them on monitors.

Locks: a change of a tag takes the organization, as a route's change does, so no route
takes a tag that is being deleted; then the tag FOR UPDATE. A change of a monitor's tags
takes the monitor, then the tag it puts on FOR KEY SHARE. A deletion of a tag or of a
monitor deletes links of monitors before it touches those of routes."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import check_at_each_statement, delete_at_once, violated_constraint
from orgs import members, policy
from orgs.limits import require_below
from orgs.models import Organization
from orgs.policy import Action, Actor
from orgs.tenancy import current_schema

from .errors import MonitorNotFound, TagInUse, TagNameTaken, TagNotFound
from .models import ROUTE_TAG_FOREIGN_KEY, Monitor, MonitorTag, RouteTag, Tag


def list_tags() -> QuerySet[Tag]:
    return Tag.objects.order_by("pk")


def tag_by_id(pk: int) -> Tag:
    return _found(Tag.objects.all(), pk)


def create_tag(actor: Actor, name: str) -> Tag:
    policy.require(actor, Action.MANAGE_TAGS)
    with transaction.atomic():
        org, actor = members.in_turn(actor, Action.MANAGE_TAGS)
        require_below(org, "max_tags", Tag.objects.count())
        with _name_taken_as_conflict(name):
            tag = Tag.objects.create(name=name)
        audit.record(actor, Audited.TAG_CREATED, Target.tag(tag), after={"name": name})
    return tag


def rename_tag(actor: Actor, pk: int, name: str) -> None:
    """Routes and monitors point at the tag, so nothing changes for them."""
    policy.require(actor, Action.MANAGE_TAGS)
    with transaction.atomic():
        _, actor = members.in_turn(actor, Action.MANAGE_TAGS)
        tag = _found(Tag.objects.select_for_update(), pk)
        before, tag.name = tag.name, name
        with _name_taken_as_conflict(name):
            tag.save(update_fields=["name"])
        audit.record(
            actor,
            Audited.TAG_UPDATED,
            Target.tag(tag),
            {"name": before},
            {"name": name},
        )


def delete_tag(actor: Actor, pk: int) -> None:
    """It leaves every monitor, deleted ones too. One that a route filters on is
    refused, the route disabled or not: without it the route would match more."""
    tag_by_id(pk)
    policy.require(actor, Action.MANAGE_TAGS)
    with transaction.atomic():
        check_at_each_statement(ROUTE_TAG_FOREIGN_KEY)
        _, actor = members.in_turn(actor, Action.MANAGE_TAGS)
        tag = _found(Tag.objects.select_for_update(), pk)
        monitors = _delete_unless_in_use(tag)
        audit.record(
            actor,
            Audited.TAG_DELETED,
            Target.tag(tag),
            before={"name": tag.name, "monitors": monitors},
        )


def attach(actor: Actor, monitor: Monitor, tag_id: int) -> None:
    """The tag on the monitor; already there, nothing changes."""
    tag_by_id(tag_id)
    with transaction.atomic():
        monitor = _locked_to_tag(actor, monitor)
        _keep_until_the_commit(tag_id)
        links = MonitorTag.objects.filter(monitor=monitor)
        if links.filter(tag=tag_id).exists():
            return
        # In any state: one deleted meanwhile lets this request finish (docs/adr/0061).
        org = Organization.objects.get(schema_name=current_schema())
        require_below(org, "tags_per_monitor", links.count())
        before = _names_on(monitor)
        MonitorTag.objects.create(monitor=monitor, tag_id=tag_id)
        _record_tags(actor, monitor, before)


def detach(actor: Actor, monitor: Monitor, tag_id: int) -> None:
    """The tag off the monitor; not there, nothing changes."""
    tag_by_id(tag_id)
    with transaction.atomic():
        monitor = _locked_to_tag(actor, monitor)
        before = _names_on(monitor)
        delete_at_once(MonitorTag.objects.filter(monitor=monitor, tag=tag_id))
        _record_tags(actor, monitor, before)


def _locked_to_tag(actor: Actor, monitor: Monitor) -> Monitor:
    """The monitor read again under its lock, which the count of its tags needs, and
    the actor's right to tag it judged by the team it is in now."""
    current = (
        Monitor.objects.select_for_update(no_key=True).filter(pk=monitor.pk).first()
    )
    if current is None:
        raise MonitorNotFound(monitor.pk)
    policy.require(actor, Action.TAG_MONITOR, current.team_id)
    return current


def _keep_until_the_commit(tag_id: int) -> None:
    """A deletion of the tag waits, then takes it off this monitor too. The foreign
    key alone would refuse a tag gone meanwhile at the commit, as a 500."""
    locked = Tag.objects.raw(
        "SELECT id FROM tags WHERE id = %s FOR KEY SHARE", [tag_id]
    )
    if not list(locked):
        raise TagNotFound(tag_id)


def _names_on(monitor: Monitor) -> list[str]:
    names = MonitorTag.objects.filter(monitor=monitor).order_by("tag__name")
    return list(names.values_list("tag__name", flat=True))


def _record_tags(actor: Actor, monitor: Monitor, before: list[str]) -> None:
    audit.record(
        actor,
        Audited.MONITOR_UPDATED,
        Target.monitor(monitor),
        {"tags": before},
        {"tags": _names_on(monitor)},
    )


def _delete_unless_in_use(tag: Tag) -> int:
    """How many monitors had it."""
    try:
        with transaction.atomic():
            monitors = delete_at_once(MonitorTag.objects.filter(tag=tag))
            delete_at_once(Tag.objects.filter(pk=tag.pk))
    except IntegrityError as exc:
        if violated_constraint(exc) != ROUTE_TAG_FOREIGN_KEY:
            raise
        routes = RouteTag.objects.filter(tag=tag).order_by("route_id")
        raise TagInUse(list(routes.values_list("route_id", flat=True))) from exc
    return monitors


def _found(tags: QuerySet[Tag], pk: int) -> Tag:
    tag = tags.filter(pk=pk).first()
    if tag is None:
        raise TagNotFound(pk)
    return tag


@contextmanager
def _name_taken_as_conflict(name: str) -> Iterator[None]:
    """In a savepoint, so the transaction can go on."""
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_tag_name":
            raise TagNameTaken(name) from exc
        raise
