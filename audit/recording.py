"""Writing an organization's audit log: one entry per change, in the change's own
transaction and the organization's schema (docs/adr/0044). Services call record()
after their checks and their change, before the commit."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from django.db import connection

from apikeys.models import ApiKey
from core import logs
from orgs.models import Membership
from orgs.policy import Actor
from orgs.tenancy import in_organization

from .actions import ONLY_WHEN_CHANGED, Action
from .models import AuditEvent

if TYPE_CHECKING:
    from monitors.models import Monitor
    from notifications.models import Delivery, Destination
    from orgs.models import Invite


class _System(Enum):
    SYSTEM = "system"


# Pulse itself, acting as a consequence of someone's change (docs/adr/0044, D9).
SYSTEM = _System.SYSTEM
type Acting = Actor | Literal[_System.SYSTEM]


@dataclass(frozen=True)
class Target:
    """What an entry is about: the thing whose page a reader would open. `team_id`
    is the team whose role the actor's is recorded in."""

    type: str
    id: int | None
    team_id: int | None = None

    @classmethod
    def monitor(cls, monitor: Monitor) -> Target:
        return cls("monitor", monitor.pk, monitor.team_id)

    @classmethod
    def team(cls, team_id: int) -> Target:
        return cls("team", team_id, team_id)

    @classmethod
    def member(cls, membership: Membership) -> Target:
        return cls("member", membership.pk)

    @classmethod
    def invite(cls, invite: Invite) -> Target:
        return cls("invite", invite.pk)

    @classmethod
    def api_key(cls, key: ApiKey) -> Target:
        return cls("api_key", key.pk, key.team_id)

    @classmethod
    def destination(cls, destination: Destination) -> Target:
        return cls("destination", destination.pk)

    @classmethod
    def delivery(cls, delivery: Delivery) -> Target:
        return cls("delivery", delivery.pk)

    @classmethod
    def organization(cls) -> Target:
        """The organization whose schema the entry is in: its integer id is never
        shown to clients (docs/adr/0033)."""
        return cls("organization", None)


_ABSENT = object()


def record(
    actor: Acting,
    action: Action,
    target: Target,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    subject: Membership | str | None = None,
) -> AuditEvent | None:
    """The entry for a change just made. `before` and `after` hold model field names
    (docs/adr/0044); only the fields whose values differ are kept. A change of value that changed
    nothing writes nothing and returns None."""
    _require_the_changes_transaction()
    changes = _changes(before or {}, after or {})
    if not changes and action in ONLY_WHEN_CHANGED:
        return None
    actor_id, actor_email, actor_role, team_role = _identity(actor, target)
    return AuditEvent.objects.create(
        actor_id=actor_id,
        actor_email=actor_email,
        actor_role=actor_role,
        actor_team_role=team_role,
        action=action,
        target_type=target.type,
        target_id=target.id,
        subject_email=_email(subject),
        changes=changes,
        request_id=logs.request_or_task_id(),
    )


@dataclass(frozen=True)
class Consequence:
    """One row a change changed with it."""

    target: Target
    before: dict[str, Any]
    after: dict[str, Any]
    subject: Membership | str | None = None


def record_consequences(action: Action, rows: Sequence[Consequence]) -> None:
    """Pulse's own entry for each row, in their order: one INSERT, however many."""
    _require_the_changes_transaction()
    request_id = logs.request_or_task_id()
    AuditEvent.objects.bulk_create(
        AuditEvent(
            actor_email="system",
            actor_role="system",
            actor_team_role="",
            action=action,
            target_type=row.target.type,
            target_id=row.target.id,
            subject_email=_email(row.subject),
            changes=_changes(row.before, row.after),
            request_id=request_id,
        )
        for row in rows
    )


def _require_the_changes_transaction() -> None:
    if not connection.in_atomic_block:
        raise RuntimeError("an audit entry is written in its change's transaction")
    if not in_organization():
        raise RuntimeError("an audit entry is written in its organization's schema")


def _changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    for name in [*before, *(name for name in after if name not in before)]:
        old, new = before.get(name, _ABSENT), after.get(name, _ABSENT)
        if old == new:
            continue
        change = {}
        if old is not _ABSENT:
            change["before"] = old
        if new is not _ABSENT:
            change["after"] = new
        changes[name] = change
    return changes


def _identity(actor: Acting, target: Target) -> tuple[int | None, str, str, str]:
    """Who acted, as an entry keeps it: the account's id and email, or the key's
    prefix; the organization role then; the role in the target's team."""
    if actor is SYSTEM:
        return None, "system", "system", ""
    team_role = (
        "" if target.team_id is None else actor.team_roles.get(target.team_id, "")
    )
    role = actor.organization_role or "member"
    if actor.key_id is not None:
        prefix = ApiKey.objects.filter(pk=actor.key_id).values_list("prefix", flat=True)
        return None, f"key:{prefix.get()}", role, team_role
    assert actor.membership_id is not None
    person = (
        Membership.objects.select_related("user", "former_user")
        .get(pk=actor.membership_id)
        .person
    )
    if person is None:
        return None, "", role, team_role
    return person.pk, person.email, role, team_role


def _email(subject: Membership | str | None) -> str:
    if subject is None:
        return ""
    if isinstance(subject, str):
        return subject
    return "" if subject.person is None else subject.person.email
