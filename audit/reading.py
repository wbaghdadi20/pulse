"""Reading an organization's audit log: who sees which entries (docs/adr/0044)."""

from datetime import datetime
from typing import Any, TypedDict

from django.db.models import Case, F, Func, IntegerField, JSONField, Q, QuerySet, When

from orgs import policy
from orgs.models import Membership

from .actions import Action
from .bounds import MAX_CHANGES_BYTES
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
    """The entries this person may see, narrowed by the filters, without their
    `changes`: with_changes() reads those of one page. Lazy: the view's keyset pages
    order it, newest first."""
    actor = policy.Actor.of(membership, factor)
    policy.require(actor, policy.Action.READ_OWN_ENTRIES)
    rows = AuditEvent.objects.defer("changes")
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


class _StoredBytes(Func):
    template = "octet_length((%(expressions)s)::text)"
    output_field = IntegerField()


class _OnlyNames(Func):
    """What an entry too large to answer still says: which fields changed."""

    template = (
        "(SELECT jsonb_object_agg(name, '{\"shortened\": true}'::jsonb) "
        "FROM jsonb_object_keys(%(expressions)s) AS name)"
    )
    output_field = JSONField()


def with_changes(page: list[AuditEvent]) -> list[AuditEvent]:
    """The page's entries with their `changes`. record() keeps those small; Postgres
    measures them all the same before any reach this process, for an entry that some
    other way made large."""
    stored = AuditEvent.objects.filter(pk__in=[entry.pk for entry in page])
    changes: dict[int, Any] = dict(
        stored.annotate(bytes=_StoredBytes(F("changes")))
        .annotate(
            shown=Case(
                When(bytes__lte=MAX_CHANGES_BYTES, then=F("changes")),
                default=_OnlyNames(F("changes")),
            )
        )
        .values_list("pk", "shown")
    )
    kept = [entry for entry in page if entry.pk in changes]  # retention took the rest
    for entry in kept:
        entry.changes = changes[entry.pk]
    return kept
