"""Business-rule errors, shared by every app.

These know nothing about HTTP. Services raise them; the DRF exception handler
(core/exception_handler.py) turns them into status codes for API requests, and
Celery tasks can catch them as plain Python exceptions.
"""

from datetime import datetime


class DomainError(Exception):
    """Base class for errors caused by breaking a business rule."""


class NotFoundError(DomainError):
    """The thing asked for doesn't exist."""


class ConflictError(DomainError):
    """The change clashes with existing data. `code` tells a client which clash it
    is, with the values in `extra`; without one the answer is the detail alone."""

    def __init__(
        self, message: str, *, code: str | None = None, **extra: int | datetime
    ) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


class AuthenticationError(DomainError):
    """The caller did not prove who they are. `code`, when given, tells a client
    what to do next; `answer` is more for the body, which no cache then keeps."""

    def __init__(
        self,
        message: str = "",
        code: str | None = None,
        answer: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.answer = answer or {}


class ForbiddenError(DomainError):
    """The caller is known and may not do this now. `code` tells a client why, so it
    can act on it: ask for the password again, say."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class InvalidInputError(DomainError):
    """The input breaks a rule. `field` names the input it is about; `messages`, when
    it breaks several, says each."""

    def __init__(
        self, message: str, field: str, messages: list[str] | None = None
    ) -> None:
        super().__init__(message)
        self.field = field
        self.messages = messages or [message]


class LimitReached(ConflictError):
    """The organization holds as many as one of its limits allows (orgs/limits.py)."""

    def __init__(self, limit: str, value: int) -> None:
        super().__init__(
            f"This organization has reached its limit of {value} for {limit}."
        )
        self.limit = limit
        self.value = value


class TooManyAttemptsError(DomainError):
    """`limit` names the organization's limit that was reached, when one was."""

    def __init__(self, retry_after: int, limit: str | None = None) -> None:
        super().__init__("Too many attempts.")
        self.retry_after = retry_after
        self.limit = limit


class UnavailableError(DomainError):
    def __init__(self, message: str, retry_after: int = 5) -> None:
        super().__init__(message)
        self.retry_after = retry_after
