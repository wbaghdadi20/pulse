from accounts.authentication import INVALID
from core.errors import AuthenticationError, NotFoundError


class InvalidKey(AuthenticationError):
    """Unknown here, revoked, expired, malformed, or sent where keys are not taken:
    the bad token's answer, so none can be told from another."""

    def __init__(self) -> None:
        super().__init__(INVALID)


class ApiKeyNotFound(NotFoundError):
    def __init__(self, pk: int) -> None:
        super().__init__(f"API key {pk} not found.")
        self.pk = pk
