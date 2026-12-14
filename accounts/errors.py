from core.errors import (
    AuthenticationError,
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
)


class EmailTaken(ConflictError):
    def __init__(self) -> None:
        super().__init__("An account with this email already exists.")


class InvalidCredentials(AuthenticationError):
    """Unknown email and wrong password are one error: which it was stays private."""

    def __init__(self) -> None:
        super().__init__("Invalid email or password.")


class InvalidRefreshToken(AuthenticationError):
    """Unknown, expired, used, or of an ended session: one error, one answer."""

    def __init__(self) -> None:
        super().__init__("Invalid or expired refresh token.")


class NoSuchSession(NotFoundError):
    """Unknown, ended, or someone else's: one answer, so ids say nothing."""

    def __init__(self) -> None:
        super().__init__("Not found.")


class SessionEnded(AuthenticationError):
    """The token's session ended while the request ran: a 401 with the token check's
    message."""

    def __init__(self) -> None:
        super().__init__("Invalid or expired token.")


class InvalidPassword(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Wrong password.", "invalid_password")


class ReauthRequired(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Confirm your password.", "reauth_required")


class NoAccountToRecover(NotFoundError):
    """Unknown, or nobody can log in to it: one message for both."""

    def __init__(self) -> None:
        super().__init__("No account that can log in has this email.")


class PasswordResetOff(NotFoundError):
    """Pulse sends no mail: the reset routes do not exist."""

    def __init__(self) -> None:
        super().__init__("Not found.")


class InvalidResetToken(InvalidInputError):
    """Unknown, used, replaced by a newer one, or expired: one answer."""

    def __init__(self) -> None:
        super().__init__("This link is not valid any more.", "token")


class WeakPassword(InvalidInputError):
    """A new password sign-up's rules refuse, with each rule's words."""

    def __init__(self, messages: list[str]) -> None:
        super().__init__(messages[0], "password", messages)


class SignupClosed(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Sign-up is closed: join with an invitation.", "signup_closed")
