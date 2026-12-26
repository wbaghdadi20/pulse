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


class NoSuchAccount(NotFoundError):
    def __init__(self) -> None:
        super().__init__("No account has this email.")


class OwnsOrganizations(ConflictError):
    """Deactivating their owner would leave these with nobody to run them."""

    def __init__(self, slugs: list[str]) -> None:
        super().__init__(
            f"It owns {', '.join(slugs)}: ownership is transferred first (POST "
            "/t/<slug>/ownership/), or the organization deleted. Nothing changed."
        )
        self.slugs = slugs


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


class MfaRequiredForRole(ConflictError):
    """Owners and admins keep their second factor: the operator's reset is the only
    way to remove it (docs/adr/0056)."""

    def __init__(self) -> None:
        super().__init__(
            "Your role in an organization needs a second factor: it cannot be "
            "removed while you hold it.",
            code="mfa_required_for_role",
        )


class NoSecondFactor(NotFoundError):
    """None set up, or none waiting to be confirmed: the factor asked for does not
    exist."""

    def __init__(self) -> None:
        super().__init__("Not found.")


class InvalidMfaCode(ForbiddenError):
    def __init__(self) -> None:
        super().__init__("Wrong code.", "invalid_mfa_code")


class WrongConfirmationCode(InvalidInputError):
    def __init__(self) -> None:
        super().__init__("Wrong code: enter the one your app shows now.", "code")


class CodeRequired(InvalidInputError):
    def __init__(self) -> None:
        super().__init__("Required for an account with a second factor.", "code")


class MfaCodeRequired(AuthenticationError):
    """The password was right; the account's second factor is next, at /login/mfa
    with this challenge."""

    def __init__(self, challenge: str) -> None:
        super().__init__(
            "Enter the code from your authenticator app.",
            "mfa_code_required",
            {"challenge": challenge},
        )


class ChallengeExpired(AuthenticationError):
    """Unknown, used, older than 5 minutes, or made before a password change: one
    answer. Log in again."""

    def __init__(self) -> None:
        super().__init__(
            "This login has expired: log in again.", "mfa_challenge_expired"
        )


class InvalidLoginCode(AuthenticationError):
    def __init__(self) -> None:
        super().__init__("Wrong code.", "invalid_mfa_code")
