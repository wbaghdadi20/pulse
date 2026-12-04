"""Teams. No HTTP in here. Every read of teams starts from _teams(). Every change
checks its own action (orgs/policy.py); deleting a team also ends its people's
places in it, so it takes the organization's row lock first, as every change to
people does (orgs/members.py)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, QuerySet
from django.db.models.functions import Lower

from core.db import check_at_each_statement, delete_at_once, violated_constraint
from monitors.models import TEAM_FOREIGN_KEY
from orgs import members, policy
from orgs.models import Membership
from orgs.policy import Action, Actor

from .errors import TeamHasMonitors, TeamNameTaken, TeamNotFound, UnknownTeam
from .models import Team, TeamMember, TeamRole


def _teams() -> QuerySet[Team]:
    return Team.objects.all()


def _people() -> QuerySet[TeamMember]:
    return TeamMember.objects.select_related(
        "membership__user", "membership__organization"
    ).order_by("membership__user__email", "id")


def _with_size_and_leads() -> QuerySet[Team]:
    """Each team with `member_count` and its `leads`: two queries, however many."""
    return (
        _teams()
        .annotate(member_count=Count("members"))
        .prefetch_related(
            Prefetch("members", _people().filter(role=TeamRole.LEAD), to_attr="leads")
        )
    )


def list_teams() -> QuerySet[Team]:
    # Lazy: the paginator counts and slices first. lower(name) is uq_team_name's
    # expression, so the order is total.
    return _with_size_and_leads().order_by(Lower("name"))


def get_team(pk: int) -> Team:
    """The team with its `roster` too: everyone in it, by email."""
    try:
        return (
            _with_size_and_leads()
            .prefetch_related(Prefetch("members", _people(), to_attr="roster"))
            .get(pk=pk)
        )
    except Team.DoesNotExist:
        raise TeamNotFound(pk) from None


def team_by_id(pk: int) -> Team:
    """The team alone, without its people: for a change to it."""
    team = _teams().filter(pk=pk).first()
    if team is None:
        raise TeamNotFound(pk)
    return team


def given_team(pk: int, field: str) -> Team:
    """The team a body or a query names in `field`: an id that is no team of this
    organization is a 400 on that field, not a 404."""
    try:
        return team_by_id(pk)
    except TeamNotFound:
        raise UnknownTeam(field) from None


def teams_of(membership: Membership) -> QuerySet[TeamMember]:
    """The person's places in teams, each with its team, by the team's name: one
    query."""
    return (
        TeamMember.objects.select_related("team")
        .filter(membership=membership)
        .order_by(Lower("team__name"))
    )


def create_team(actor: Actor, name: str) -> Team:
    policy.require(actor, Action.CREATE_TEAM)
    with _name_taken_as_conflict(name):
        team = Team.objects.create(name=name)
    return team


def change_team(actor: Actor, team: Team, changes: dict[str, Any]) -> None:
    policy.require(actor, Action.CHANGE_TEAM, team.pk)
    if not changes:
        return
    with _name_taken_as_conflict(changes.get("name", team.name)):
        changed = _teams().filter(pk=team.pk).update(**changes)
    if not changed:
        raise TeamNotFound(team.pk)


def delete_team(caller: Membership, pk: int) -> None:
    """The role is checked before the organization's lock too, so a caller who may
    not delete never holds it."""
    team_by_id(pk)
    policy.require(Actor.of(caller), Action.DELETE_TEAM)
    with transaction.atomic():
        check_at_each_statement(TEAM_FOREIGN_KEY)
        org = members.lock_organization(caller.organization_id)
        actor = members.require_again(caller, Action.DELETE_TEAM)
        team = _teams().select_for_update().filter(pk=pk).first()
        if team is None:
            raise TeamNotFound(pk)
        _delete_unless_in_use(team)
    members.log_change("team_deleted", actor.user_id, f"team {pk} ({team.name})", org)


def _delete_unless_in_use(team: Team) -> None:
    """The monitors' team foreign key, checked at the DELETE, refuses while one is in
    it, one committed while this waited for the team's row included."""
    try:
        with transaction.atomic():
            delete_at_once(_teams().filter(pk=team.pk))
    except IntegrityError as exc:
        if violated_constraint(exc) != TEAM_FOREIGN_KEY:
            raise
        raise TeamHasMonitors(max(team.monitors.count(), 1)) from exc


@contextmanager
def _name_taken_as_conflict(name: str) -> Iterator[None]:
    """In a savepoint, so a surrounding transaction can go on."""
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_team_name":
            raise TeamNameTaken(name) from exc
        raise
