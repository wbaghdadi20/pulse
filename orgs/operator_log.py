"""The operator log, public.operator_events: what operators did, and every
organization created, kept after the organization is gone (docs/adr/0044). Read with
make operator-log."""

from enum import StrEnum
from typing import Any

from django.db import connection

from core import logs

from .models import OperatorEvent, Organization
from .tenancy import in_public


class OperatorAction(StrEnum):
    ORGANIZATION_CREATED = "organization.created"
    RECOVERY_ISSUED = "recovery.issued"
    RECOVERY_ENDED = "recovery.ended"
    SESSIONS_ENDED = "sessions.ended"
    OWNER_INVITE_ISSUED = "owner_invite.issued"
    ORGANIZATION_DROPPED = "organization.dropped_unclaimed"
    SECRETS_REENCRYPTED = "secrets.reencrypted"
    MFA_RESET = "mfa.reset"
    USER_DEACTIVATED = "user.deactivated"
    SLUG_HELD = "slug.held"
    # By its owner, through the API, or restored by an operator (docs/adr/0061).
    ORGANIZATION_DELETED = "organization.deleted"
    ORGANIZATION_RESTORED = "organization.restored"
    # An operator's confirmed restore that changed nothing.
    ORGANIZATION_RESTORE_REFUSED = "organization.restore_refused"
    # By the daily purge, past its grace period (docs/adr/0059).
    ORGANIZATION_PURGED = "organization.purged"
    # Written by backup/backup.py, which runs without Django, in its own SQL.
    ORGANIZATION_RESTORED_FROM_DUMP = "organization.restored_from_dump"
    ORGANIZATION_RESTORE_UNDONE = "organization.restore_undone"


def record(
    actor: str,
    action: OperatorAction,
    *,
    organization: Organization | None,
    changes: dict[str, Any],
    ran_by: str = "",
) -> OperatorEvent:
    """In the transaction of the change it records."""
    if not connection.in_atomic_block:
        raise RuntimeError("an operator event is written in its change's transaction")
    with in_public():
        return OperatorEvent.objects.create(
            actor=actor,
            ran_by=ran_by,
            action=action,
            organization_id=None if organization is None else organization.pk,
            organization_slug="" if organization is None else organization.slug or "",
            changes=changes,
            request_id=logs.request_or_task_id(),
        )
