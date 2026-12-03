"""Teams. No HTTP in here. Every read of teams starts from _teams()."""

from django.db.models import QuerySet

from .errors import UnknownTeam
from .models import Team


def _teams() -> QuerySet[Team]:
    return Team.objects.all()


def given_team(pk: int, field: str) -> Team:
    """The team a body or a query names in `field`: an id that is no team of this
    organization is a 400 on that field, not a 404."""
    team = _teams().filter(pk=pk).first()
    if team is None:
        raise UnknownTeam(field)
    return team
