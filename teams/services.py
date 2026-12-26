"""Teams and their people. No HTTP in here. Every read of teams starts from
_teams(). Every change checks its own action (orgs/policy.py); those that change
who is in a team, deleting one included, take the organization's row lock first,
as every change to people does, then the team's row (orgs/members.py)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Prefetch, QuerySet
from django.db.models.functions import Lower

from accounts.models import User
from apikeys.models import API_KEY_TEAM_FOREIGN_KEY, ApiKey
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import check_at_each_statement, delete_at_once, violated_constraint
from monitors import target_history
from monitors.models import TEAM_FOREIGN_KEY, AlertRoute, Monitor
from orgs import members, policy
from orgs.models import Membership, Organization
from orgs.policy import Action, Actor, SecondFactor

from .errors import (
    AlreadyInTeam,
    TeamHasKeys,
    TeamHasMonitors,
    TeamHasRoutes,
    TeamMemberNotFound,
    TeamNameTaken,
    TeamNotFound,
    UnknownTeam,
)
from .models import Team, TeamMember, TeamRole, TeamTargetVersion

# Putting someone in a team, or taking someone else out of it, needs the action of
# the role they get or hold there. Leaving needs none.
ADD_ACTION: dict[str, Action] = {
    TeamRole.LEAD: Action.SET_TEAM_LEAD,
    TeamRole.MEMBER: Action.ADD_TEAM_MEMBER,
}
REMOVE_ACTION: dict[str, Action] = {
    TeamRole.LEAD: Action.SET_TEAM_LEAD,
    TeamRole.MEMBER: Action.REMOVE_TEAM_MEMBER,
}


AUDITED_FIELDS = ("name", "degraded_latency_ms", "availability_target")


def _audited(team: Team) -> dict[str, Any]:
    return {field: getattr(team, field) for field in AUDITED_FIELDS}


def _teams() -> QuerySet[Team]:
    return Team.objects.all()


def _people() -> QuerySet[TeamMember]:
    return TeamMember.objects.select_related(
        "membership__user", "membership__organization"
    ).order_by("membership__user__email", "id")


def _as_shown() -> QuerySet[Team]:
    """Each team with `member_count`, its target's dates and its `leads`: two
    queries, however many."""
    targets = TeamTargetVersion.objects.filter(team_id=OuterRef("pk"))
    return (
        _teams()
        .annotate(member_count=Count("members"), **target_history.dates(targets))
        .prefetch_related(
            Prefetch("members", _people().filter(role=TeamRole.LEAD), to_attr="leads")
        )
    )


def list_teams() -> QuerySet[Team]:
    # Lazy: the paginator counts and slices first. lower(name) is uq_team_name's
    # expression, so the order is total.
    return _as_shown().order_by(Lower("name"))


def get_team(pk: int) -> Team:
    """The team with its `roster` too: everyone in it, by email."""
    try:
        return (
            _as_shown()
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


def team_member(team: Team, membership_pk: int, *, active: bool = False) -> TeamMember:
    """Someone's place in the team, as its roster shows it; with `active`, only
    while their account exists."""
    entry = _place(team, membership_pk, active).first()
    if entry is None:
        raise TeamMemberNotFound(team.pk, membership_pk)
    return entry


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
    with transaction.atomic():
        with _name_taken_as_conflict(name):
            team = Team.objects.create(name=name)
        audit.record(
            actor, Audited.TEAM_CREATED, Target.team(team.pk), after=_audited(team)
        )
    return team


def change_team(actor: Actor, team: Team, changes: dict[str, Any]) -> None:
    """The team's row is locked before it changes: its audit entry's "before" is
    what any change before this one left."""
    policy.require(actor, Action.CHANGE_TEAM, team.pk)
    if not changes:
        return
    with transaction.atomic():
        before = (
            _teams()
            .select_for_update(no_key=True)
            .filter(pk=team.pk)
            .values(*AUDITED_FIELDS)
            .first()
        )
        if before is None:
            raise TeamNotFound(team.pk)
        with _name_taken_as_conflict(changes.get("name", team.name)):
            _teams().filter(pk=team.pk).update(**changes)
        audit.record(
            actor,
            Audited.TEAM_UPDATED,
            Target.team(team.pk),
            before,
            {**before, **changes},
        )
        target = changes.get("availability_target", before["availability_target"])
        if target != before["availability_target"]:
            target_history.change(TeamTargetVersion, target, team_id=team.pk)


def delete_team(actor: Actor, pk: int) -> None:
    """The role is checked before the organization's lock too, so a caller who may
    not delete never holds it. A team with a usable API key is refused, its ended
    keys go with it; so is one an alert route filters on, enabled or not: without its
    team the route would match every monitor (docs/adr/0070)."""
    team_by_id(pk)
    policy.require(actor, Action.DELETE_TEAM)
    with transaction.atomic():
        check_at_each_statement(TEAM_FOREIGN_KEY)
        check_at_each_statement(API_KEY_TEAM_FOREIGN_KEY)
        org = members.lock_this_organization()
        actor, user_id = members.again(actor)
        policy.require(actor, Action.DELETE_TEAM)
        team = _teams().select_for_update().filter(pk=pk).first()
        if team is None:
            raise TeamNotFound(pk)
        usable = ApiKey.objects.usable().filter(team=team).count()
        if usable:
            raise TeamHasKeys(usable)
        # Exact: every change of a route takes the organization's lock too.
        routes = AlertRoute.objects.filter(team=team).count()
        if routes:
            raise TeamHasRoutes(routes)
        delete_at_once(ApiKey.objects.filter(team=team))
        _move_out_deleted_monitors(actor, team)
        audit.record(
            actor, Audited.TEAM_DELETED, Target.team(team.pk), before=_audited(team)
        )
        _delete_unless_in_use(team)
    members.log_change(
        "team_deleted",
        user_id,
        f"team {pk} ({team.name})",
        org,
        **members.key_ids_of(actor),
    )


def _move_out_deleted_monitors(actor: Actor, team: Team) -> None:
    """Its deleted monitors go to organization level, restorable there by the owner
    and admins until they are purged (docs/adr/0048). Live ones still refuse."""
    deleted = list(
        Monitor.all_objects.select_for_update(no_key=True)
        .filter(team=team, deleted_at__isnull=False)
        .order_by("pk")
    )
    if deleted:
        Monitor.all_objects.filter(pk__in=[m.pk for m in deleted]).update(team=None)
    for monitor in deleted:
        audit.record(
            actor,
            Audited.MONITOR_MOVED,
            Target.monitor(monitor),
            {"team_id": team.pk},
            {"team_id": None},
        )


def _delete_unless_in_use(team: Team) -> None:
    """The team foreign keys of monitors and API keys, checked at the DELETE, refuse
    while one is in it, one committed while this waited for the team's row
    included."""
    try:
        with transaction.atomic():
            delete_at_once(_teams().filter(pk=team.pk))
    except IntegrityError as exc:
        constraint = violated_constraint(exc)
        if constraint == TEAM_FOREIGN_KEY:
            raise TeamHasMonitors(max(team.monitors.count(), 1)) from exc
        if constraint == API_KEY_TEAM_FOREIGN_KEY:
            raise TeamHasKeys(max(team.api_keys.count(), 1)) from exc
        raise


def add_team_member(
    caller: Membership, team: Team, email: str, role: str, *, factor: SecondFactor
) -> TeamMember:
    """The organization's active member with this email, put in the team. The
    role is checked before the email is looked up: whether an email is a member's
    is not for a caller who may not add to learn."""
    action = ADD_ACTION[role]
    policy.require(Actor.of(caller, factor), action, team.pk)
    with transaction.atomic():
        org, fresh, team = _lock(caller, team.pk)
        actor = Actor.of(fresh, factor)
        policy.require(actor, action, team.pk)
        person = members.active_member_with_email(email)
        _record_place(actor, Audited.TEAM_MEMBER_ADDED, team, person, after=role)
        try:
            with transaction.atomic():
                entry = TeamMember.objects.create(
                    team=team, membership=person, role=role
                )
        except IntegrityError as exc:
            if violated_constraint(exc) != "uq_team_member":
                raise
            raise AlreadyInTeam(User.objects.normalize_email(email)) from exc
    _log_change("team_member_added", fresh, entry, f"to {_named(team)} as {role}", org)
    return entry


def change_team_member(
    caller: Membership, entry: TeamMember, role: str, *, factor: SecondFactor
) -> TeamMember:
    """A member made lead, or a lead member; the same role again changes nothing.
    The last lead may be made a member: the owner and admins act for a team with
    none."""
    policy.require(Actor.of(caller, factor), Action.SET_TEAM_LEAD)
    with transaction.atomic():
        org, fresh, team = _lock(caller, entry.team_id)
        entry = _locked_place(team, entry.membership_id, active=True)
        actor = Actor.of(fresh, factor)
        policy.require(actor, Action.SET_TEAM_LEAD)
        if entry.role == role:
            return entry
        _record_place(
            actor,
            Audited.TEAM_MEMBER_ROLE_CHANGED,
            team,
            entry.membership,
            before=entry.role,
            after=role,
        )
        TeamMember.objects.filter(pk=entry.pk).update(role=role)
        entry.role = role
    _log_change(
        "team_member_role_changed", fresh, entry, f"in {_named(team)} to {role}", org
    )
    return entry


def remove_team_member(
    caller: Membership, entry: TeamMember, *, factor: SecondFactor
) -> None:
    """Someone taken out of the team, or the caller leaving it. The last lead may
    leave or be removed."""
    _require_to_remove(Actor.of(caller, factor), entry)
    with transaction.atomic():
        org, fresh, team = _lock(caller, entry.team_id)
        entry = _locked_place(team, entry.membership_id)
        actor = Actor.of(fresh, factor)
        _require_to_remove(actor, entry)
        leaving = entry.membership_id == fresh.pk
        _record_place(
            actor,
            Audited.TEAM_MEMBER_LEFT if leaving else Audited.TEAM_MEMBER_REMOVED,
            team,
            entry.membership,
            before=entry.role,
        )
        delete_at_once(TeamMember.objects.filter(pk=entry.pk))
    _log_change(
        "team_left" if leaving else "team_member_removed",
        fresh,
        entry,
        f"from {_named(team)}, was {entry.role}",
        org,
    )


def _record_place(
    actor: Actor,
    action: Audited,
    team: Team,
    person: Membership,
    *,
    before: str | None = None,
    after: str | None = None,
) -> None:
    """Before the team member row changes: the actor's role in the team is the one
    they acted with, even on their own place."""
    audit.record(
        actor,
        action,
        Target.team(team.pk),
        {} if before is None else {"role": before},
        {} if after is None else {"role": after},
        subject=person,
    )


def _require_to_remove(actor: Actor, entry: TeamMember) -> None:
    if entry.membership_id == actor.membership_id:
        policy.require_own_change(actor)
    else:
        policy.require(actor, REMOVE_ACTION[entry.role], entry.team_id)


def _lock(caller: Membership, team_pk: int) -> tuple[Organization, Membership, Team]:
    """The organization's row, the caller read again under it, then the team's
    row: the lock order of every change to people (orgs/members.py). Deleting a
    team takes the organization's row first, so it already waits; the team's row
    also keeps out any delete that would not, until the commit, where
    team_members.team_id is checked."""
    org = members.lock_organization(caller.organization_id)
    fresh = members.read_again(caller)
    team = _teams().select_for_update(no_key=True).filter(pk=team_pk).first()
    if team is None:
        raise TeamNotFound(team_pk)
    return org, fresh, team


def _locked_place(team: Team, membership_pk: int, active: bool = False) -> TeamMember:
    entry = _place(team, membership_pk, active).select_for_update(of=("self",)).first()
    if entry is None:
        raise TeamMemberNotFound(team.pk, membership_pk)
    return entry


def _place(team: Team, membership_pk: int, active: bool) -> QuerySet[TeamMember]:
    places = _people().filter(team=team, membership_id=membership_pk)
    return places.filter(membership__user__isnull=False) if active else places


def _named(team: Team) -> str:
    return f"team {team.pk} ({team.name})"


def _log_change(
    action: str, caller: Membership, entry: TeamMember, what: str, org: Organization
) -> None:
    members.log_change(
        action,
        caller.user_id,
        f"membership {entry.membership_id} {what}",
        org,
        team_id=entry.team_id,
        membership_id=entry.membership_id,
    )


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
