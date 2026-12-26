"""Reading an organization's audit log: who sees which entries (docs/adr/0044)."""

from datetime import datetime
from typing import TypedDict

from django.db.models import Q, QuerySet

from orgs import policy
from orgs.models import Membership

from .actions import Action
from .models import AuditEvent


class Filters(TypedDict, total=False):
    # Who acted, or whom the change is about, by the email they had then.
    person: str
    monitor: int
    action: Action
    # On `at`: `from` included, `to` left out.
    since: datetime
    until: datetime


def list_entries(
    membership: Membership, factor: policy.SecondFactor, filters: Filters
) -> QuerySet[AuditEvent]:
    """The entries this person may see, narrowed by the filters. Lazy: the view's
    keyset pages order it, newest first."""
    actor = policy.Actor.of(membership, factor)
    policy.require(actor, policy.Action.READ_OWN_ENTRIES)
    rows = AuditEvent.objects.all()
    if not policy.allows(actor, policy.Action.READ_AUDIT_LOG):
        rows = rows.filter(actor_id=membership.user_id)
    if "person" in filters:
        email = filters["person"]
        rows = rows.filter(Q(actor_email=email) | Q(subject_email=email))
    if "monitor" in filters:
        rows = rows.filter(target_type="monitor", target_id=filters["monitor"])
    if "action" in filters:
        rows = rows.filter(action=filters["action"])
    if "since" in filters:
        rows = rows.filter(at__gte=filters["since"])
    if "until" in filters:
        rows = rows.filter(at__lt=filters["until"])
    return rows
