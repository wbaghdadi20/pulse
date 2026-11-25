"""Business-rule errors, shared by every app.

These know nothing about HTTP. Services raise them; the DRF exception handler
(core/exception_handler.py) turns them into status codes for API requests, and
Celery tasks can catch them as plain Python exceptions.
"""


class DomainError(Exception):
    """Base class for errors caused by breaking a business rule."""


class NotFoundError(DomainError):
    """The thing asked for doesn't exist."""


class ConflictError(DomainError):
    """The change clashes with existing data."""


class AuthenticationError(DomainError):
    """The caller did not prove who they are."""


class ForbiddenError(DomainError):
    """The caller is known and may not do this now. `code` tells a client why, so it
    can act on it: ask for the password again, say."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class InvalidInputError(DomainError):
    """The input breaks a rule. `field` names the input it is about."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


class TooManyAttemptsError(DomainError):
    """Over a limit: wait `retry_after` seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("Too many attempts.")
        self.retry_after = retry_after


class UnavailableError(DomainError):
    """It cannot be done now, and may succeed if tried again in `retry_after` seconds."""

    def __init__(self, message: str, retry_after: int = 5) -> None:
        super().__init__(message)
        self.retry_after = retry_after
