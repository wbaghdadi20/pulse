from datetime import UTC, datetime
from enum import StrEnum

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
    be kept through a new URL, nor its URL through a new secret."""

    def __init__(self, pk: int) -> None:
        super().__init__(
            f"Destination {pk} was sealed with a key Pulse no longer has, so its URL "
            "and its secret cannot be changed. Delete it and create it again."
        )
        self.pk = pk


class NoSecretToRotate(InvalidInputError):
    def __init__(self) -> None:
        super().__init__(
            "A Slack or email destination has no secret to rotate; change its URL "
            "instead.",
            "type",
        )


class RotationInProgress(ConflictError):
    """The secret the last planned rotation replaced still signs: another would
    destroy it while the receiver may hold only that one (docs/adr/0068)."""

    def __init__(self, until: datetime) -> None:
        super().__init__(
            "A planned rotation is under way until "
            f"{until.astimezone(UTC):%Y-%m-%d %H:%M} UTC. Another can begin after it, "
            "or once you end the old secret (DELETE .../previous-secret/). After a "
            "leak, rotate with mode immediate.",
            code="rotation_in_progress",
            previous_valid_until=until,
        )
        self.until = until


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
