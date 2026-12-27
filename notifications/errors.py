from enum import StrEnum

from core.errors import ConflictError, InvalidInputError, NotFoundError

from .router import RouteCounts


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
    """The destination was told of incidents not yet ended, or may still be as their
    fallback: a new address or a deletion changes who hears of them. Asked again with
    confirm, it goes ahead."""

    def __init__(
        self, count: int, named_by: RouteCounts, uncovered_monitors: int
    ) -> None:
        incidents = "open incident" if count == 1 else "open incidents"
        super().__init__(
            f"This destination has {count} {incidents}. Send ?confirm=true to go ahead.",
            code="open_incidents",
            count=count,
            routes=named_by.routes,
            fallback_routes=named_by.fallback_routes,
            uncovered_monitors=uncovered_monitors,
        )
        self.count = count


class DestinationInUse(ConflictError):
    """No incident is open, and enabled routes send to the destination: deleted, what
    they match may reach nobody. Asked again with confirm, it goes ahead."""

    def __init__(self, named_by: RouteCounts, uncovered_monitors: int) -> None:
        routes = (
            "1 route sends"
            if named_by.routes == 1
            else f"{named_by.routes} routes send"
        )
        super().__init__(
            f"{routes} alerts to this destination. Send ?confirm=true to go ahead.",
            code="destination_in_use",
            count=0,
            routes=named_by.routes,
            fallback_routes=named_by.fallback_routes,
            uncovered_monitors=uncovered_monitors,
        )


class DeliveryNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"Delivery {pk} not found.")
        self.pk = pk


class DestinationGone(NotFoundError):
    """A delivery to a deleted destination, purged or not: it is listed, but there is
    nowhere to send it again."""

    def __init__(self, delivery_pk: int, destination_pk: int) -> None:
        super().__init__(
            f"Delivery {delivery_pk} went to destination {destination_pk}, which was "
            "deleted."
        )
        self.pk = delivery_pk


class NotRetried(StrEnum):
    """Why a delivery is not sent again, in the order checked."""

    IN_PROGRESS = "in_progress"
    ALREADY_SENT = "already_sent"
    NOT_RETRYABLE = "not_retryable"
    CONTENT_PURGED = "content_purged"
    DESTINATION_INACTIVE = "destination_inactive"
    SUPERSEDED = "superseded"


class RetryRefused(ConflictError):
    MESSAGES = {
        NotRetried.IN_PROGRESS: "It is still being sent: retry it once it has failed "
        "or expired.",
        NotRetried.ALREADY_SENT: "It was sent.",
        NotRetried.NOT_RETRYABLE: "It was cancelled (skipped): only a failed or "
        "expired delivery is sent again.",
        NotRetried.CONTENT_PURGED: "A purge removed what it said: there is nothing "
        "to send.",
        NotRetried.DESTINATION_INACTIVE: "Its destination is inactive. Switch it on "
        "first.",
        NotRetried.SUPERSEDED: "A later notification of the same incident was sent, "
        "or is being sent, to this destination: this one would arrive after it.",
    }

    def __init__(self, pk: int, code: NotRetried) -> None:
        super().__init__(
            f"Delivery {pk} is not sent again. {self.MESSAGES[code]}", code=code
        )
        self.pk = pk


class DestinationInactive(ConflictError):
    def __init__(self, pk: int) -> None:
        super().__init__(
            f"Destination {pk} is inactive. Switch it on to test it.",
            code="destination_inactive",
        )
        self.pk = pk
