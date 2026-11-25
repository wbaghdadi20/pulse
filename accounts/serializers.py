from typing import Any

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from orgs.models import NAME_MAX_LENGTH as MAX_ORGANIZATION_NAME_LENGTH
from orgs.models import Membership
from orgs.serializers import MembershipSerializer
from orgs.slugs import MAX_LENGTH as MAX_SLUG_LENGTH
from orgs.slugs import MIN_LENGTH as MIN_SLUG_LENGTH
from orgs.slugs import validate_slug

from .models import User

# Hashing cost grows with the input, so a password has a ceiling as well as a floor.
MAX_PASSWORD_LENGTH = 128
# A refresh token is 43 characters; anything far longer is not one.
MAX_REFRESH_TOKEN_LENGTH = 128


# No password rules on /login: they would describe the policy to whoever guesses.
class CredentialsSerializer(serializers.Serializer[Any]):
    """An account's email and password."""

    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(
        write_only=True, max_length=MAX_PASSWORD_LENGTH, trim_whitespace=False
    )


class SignupSerializer(CredentialsSerializer):
    """A new account and the organization it owns, created together. The password
    needs at least 8 characters, not only digits, not a common one and not close to
    the email."""

    organization_name = serializers.CharField(max_length=MAX_ORGANIZATION_NAME_LENGTH)
    # In every URL of the organization, and its schema's name: never changes.
    slug = serializers.CharField(
        max_length=MAX_SLUG_LENGTH,
        trim_whitespace=False,
        validators=[validate_slug],
        help_text=f"{MIN_SLUG_LENGTH} to {MAX_SLUG_LENGTH} lowercase letters, "
        "digits and single hyphens, starting with a letter. In every URL of the "
        "organization; it never changes.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        try:
            # AUTH_PASSWORD_VALIDATORS; the user lets it reject "password = my email".
            validate_password(attrs["password"], user=User(email=attrs["email"]))
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": exc.messages}) from exc
        return attrs


class SignedUpSerializer(serializers.ModelSerializer[Membership]):
    """The new account, and the organization it now owns."""

    id = serializers.IntegerField(source="user.id")
    email = serializers.EmailField(source="user.email")
    created_at = serializers.DateTimeField(source="user.created_at")
    organization = MembershipSerializer(source="*")

    class Meta:
        model = Membership
        fields = ["id", "email", "created_at", "organization"]


class RefreshSerializer(serializers.Serializer[Any]):
    """A refresh token from `POST /login` or the last `POST /token/refresh`."""

    refresh_token = serializers.CharField(
        max_length=MAX_REFRESH_TOKEN_LENGTH,
        trim_whitespace=False,
        help_text="Works once: the answer holds the next one.",
    )


# Documents the dict accounts.views.tokens_answer builds; it shapes nothing.
class TokenSerializer(serializers.Serializer[Any]):
    """An access token, to send as `Authorization: Bearer <access_token>`, and the
    refresh token that gets the next one."""

    access_token = serializers.CharField(help_text="Send it as `Bearer <token>`.")
    token_type = serializers.ChoiceField(choices=["Bearer"])
    expires_in = serializers.IntegerField(
        help_text="Seconds the access token is valid for."
    )
    refresh_token = serializers.CharField(
        help_text="Send it to `POST /token/refresh` for new tokens. It works once."
    )
    refresh_expires_in = serializers.IntegerField(
        help_text="Seconds the refresh token is valid for: until 30 days after the "
        "login, however often it is refreshed."
    )
