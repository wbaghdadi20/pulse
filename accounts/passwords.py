"""The rule a new password meets, at sign-up and at a reset."""

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .models import User


def refusals(password: str, email: str) -> list[str]:
    """Why AUTH_PASSWORD_VALIDATORS refuse `password` for the account with `email`,
    one message per rule broken; none when it is strong enough. The email lets them
    refuse a password that is the email."""
    try:
        validate_password(password, user=User(email=email))
    except ValidationError as exc:
        return list(exc.messages)
    return []
