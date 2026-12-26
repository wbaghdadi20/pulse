"""An entry's copy in the log stream: one `audit_event` line once its change has
committed, so that whoever ships the logs elsewhere holds a copy nobody can change
from inside the database (docs/adr/0044)."""

import json
import logging
from datetime import date
from decimal import Decimal
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder

from core import logs
from orgs.models import Organization
from orgs.tenancy import current_schema, identity_of, logged_as, on_commit

from .models import AuditEvent

log = logging.getLogger(__name__)

# Text from a fixed list, or that Pulse made. Any other text may hold personal data
# (a name, an address, a URL): the line says that it changed, not its value.
LOGGED_TEXT = frozenset(
    {
        "delete_reason",
        "expected_status_classes",
        "kind",
        "method",
        "outcome",
        "prefix",
        "reason",
        "role",
        "status",
        "type",
    }
)


def log_after_commit(entry: AuditEvent, subject_id: int | None) -> None:
    """People by their account's id, never their email (docs/adr/0017). Someone
    invited has no account yet: the target is the invite."""
    by_key = entry.actor_id is None and entry.actor_role != "system"
    withheld = sorted(name for name in entry.changes if _is_personal(name, entry))
    changes = {k: v for k, v in entry.changes.items() if k not in withheld}
    fields = {
        "audit_event_id": entry.pk,
        "at": entry.at.isoformat(),
        "actor_id": entry.actor_id,
        "actor_key": entry.actor_email.removeprefix("key:") if by_key else None,
        "actor_role": entry.actor_role,
        "actor_team_role": entry.actor_team_role,
        "action": entry.action,
        "target_type": entry.target_type,
        "target_id": entry.target_id,
        "subject_id": subject_id,
        "request_id": entry.request_id,
        # As stored, whatever the formatter makes of a Decimal or a time.
        "changes": json.loads(json.dumps(changes, cls=DjangoJSONEncoder)),
        "changes_withheld": withheld,
    }
    with logged_as(_organization()):
        on_commit(lambda: log.info("audit_event", extra=fields), name="audit_event")


def _organization() -> logs.ServedOrganization:
    """The one the line must name: a signup, a restore and an operator's command
    work in a schema without serving its organization."""
    served = logs.organization.get()
    if served is not None and served.schema_name == current_schema():
        return served
    return identity_of(
        Organization.objects.any_state().get(schema_name=current_schema())
    )


def _is_personal(name: str, entry: AuditEvent) -> bool:
    if name in LOGGED_TEXT:
        return False
    return not all(_is_plain(value) for value in entry.changes[name].values())


def _is_plain(value: Any) -> bool:
    if isinstance(value, list):
        return all(isinstance(item, int) for item in value)
    return value is None or isinstance(value, int | float | Decimal | date)
