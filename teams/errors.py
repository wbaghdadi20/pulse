from core.errors import ConflictError, InvalidInputError, NotFoundError


class TeamNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Team {pk} not found.")
        self.pk = pk


class UnknownTeam(InvalidInputError):
    def __init__(self, field: str) -> None:
        super().__init__("No team of this organization has this id.", field=field)


class TeamNameTaken(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__(f'A team named "{name}" exists.')
        self.name = name


class TeamHasMonitors(ConflictError):
    def __init__(self, count: int) -> None:
        them = "it" if count == 1 else "them"
        monitors = "monitor" if count == 1 else "monitors"
        super().__init__(
            f"This team has {count} {monitors}. Move {them} to another team or to "
            "organization level first."
        )
        self.count = count
