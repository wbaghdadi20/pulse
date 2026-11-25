from core.errors import AuthenticationError, ConflictError, NotFoundError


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
