"""Teams. No HTTP in here. Every read of teams starts from _teams()."""

from django.db.models import Count, Prefetch, QuerySet
from django.db.models.functions import Lower

from .errors import TeamNotFound, UnknownTeam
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


def given_team(pk: int, field: str) -> Team:
    """The team a body or a query names in `field`: an id that is no team of this
    organization is a 400 on that field, not a 404."""
    team = _teams().filter(pk=pk).first()
    if team is None:
        raise UnknownTeam(field)
    return team
