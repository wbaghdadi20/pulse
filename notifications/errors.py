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


class OpenIncidents(ConflictError):
    """The destination was told of incidents not yet ended: a new address or a
    deletion changes who hears that they ended. Asked again with confirm, it goes
    ahead."""

    def __init__(self, count: int) -> None:
        incidents = "open incident" if count == 1 else "open incidents"
        super().__init__(
            f"This destination has {count} {incidents}. Send ?confirm=true to go ahead.",
            code="open_incidents",
            count=count,
        )
        self.count = count


class DeliveryNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Delivery {pk} not found.")
        self.pk = pk


class DestinationInactive(ConflictError):
    def __init__(self, pk: int) -> None:
        super().__init__(
            f"Destination {pk} is inactive. Switch it on to test it.",
            code="destination_inactive",
        )
        self.pk = pk
