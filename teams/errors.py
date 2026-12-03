from core.errors import InvalidInputError


class UnknownTeam(InvalidInputError):
    def __init__(self, field: str) -> None:
        super().__init__("No team of this organization has this id.", field=field)
