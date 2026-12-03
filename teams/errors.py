from core.errors import InvalidInputError, NotFoundError


class TeamNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Team {pk} not found.")
        self.pk = pk


class UnknownTeam(InvalidInputError):
    def __init__(self, field: str) -> None:
        super().__init__("No team of this organization has this id.", field=field)
