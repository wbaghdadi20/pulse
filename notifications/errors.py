from core.errors import ConflictError, InvalidInputError, NotFoundError


class DestinationNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Destination {pk} not found.")
        self.pk = pk


class DestinationNameTaken(ConflictError):
    def __init__(self, name: str) -> None:
        super().__init__(f'A destination named "{name}" exists.')
        self.name = name


class TypeCannotChange(InvalidInputError):
    def __init__(self) -> None:
        super().__init__(
            "The type of a destination cannot change. Create another one.", "type"
        )


class CredentialsUnreadable(ConflictError):
    """No configured key opens a webhook's sealed credentials, so its secret cannot
    be kept through a new URL."""

    def __init__(self, pk: int) -> None:
        super().__init__(
            f"Destination {pk} was sealed with a key Pulse no longer has, so its URL "
            "cannot be changed. Delete it and create it again."
        )
        self.pk = pk
