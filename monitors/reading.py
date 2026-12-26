"""Who may read a monitor (docs/adr/0036): the one place a per-team "members only"
switch would filter. Beside services, so that routing can ask too: services imports
alerting, which imports routing."""

from django.db.models import QuerySet

from orgs.policy import Actor

from .models import Monitor


def readable_by(caller: Actor) -> QuerySet[Monitor]:
    """Every monitor of the organization, whoever asks."""
    return Monitor.objects.all()


def contact_may_read(membership_id: int) -> bool:
    """Whether a monitor's contact may read it, so hear of it at a destination of
    their own: as readable_by, every active member, which a contact is."""
    return True
