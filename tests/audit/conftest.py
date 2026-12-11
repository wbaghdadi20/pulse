from typing import Any

from audit.models import AuditEvent
from tests.core.conftest import logged  # noqa: F401
from tests.orgs.conftest import alice, bob, carol  # noqa: F401

REQUEST_ID = "req-audit-1"

# What every entry holds, without its id and time.
FIELDS = (
    "actor_id",
    "actor_email",
    "actor_role",
    "actor_team_role",
    "action",
    "target_type",
    "target_id",
    "subject_email",
    "changes",
    "request_id",
)


def entries() -> list[dict[str, Any]]:
    """The audit log of the organization the connection is in, oldest first."""
    return list(AuditEvent.objects.order_by("id").values(*FIELDS))


def only_entry() -> dict[str, Any]:
    (entry,) = entries()
    return entry
