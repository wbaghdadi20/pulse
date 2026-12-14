from typing import Any

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from orgs.models import NAME_MAX_LENGTH as MAX_ORGANIZATION_NAME_LENGTH
from orgs.models import Membership
from orgs.serializers import MAX_TOKEN_LENGTH, MembershipSerializer
from orgs.slugs import MAX_LENGTH as MAX_SLUG_LENGTH
from orgs.slugs import MIN_LENGTH as MIN_SLUG_LENGTH
from orgs.slugs import validate_slug

from .models import AccountEvent, Session, User

# Hashing cost grows with the input, so a password has a ceiling as well as a floor.
MAX_PASSWORD_LENGTH = 128
# A refresh token, or a recovery proof, is 43 characters; anything far longer is not
# one.
MAX_REFRESH_TOKEN_LENGTH = 128
MAX_RECOVERY_PROOF_LENGTH = 128
# A reset link's token is 43 characters.
MAX_RESET_TOKEN_LENGTH = 128


# No password rules on /login: they would describe the policy to whoever guesses.
class CredentialsSerializer(serializers.Serializer[Any]):
    """An account's email and password."""

    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(
        write_only=True, max_length=MAX_PASSWORD_LENGTH, trim_whitespace=False
    )


class LoginSerializer(CredentialsSerializer):
    """An account's email and password, and the recovery proof the operator gave if
    wrong passwords on the email keep you out."""

    recovery_proof = serializers.CharField(
        required=False,
        write_only=True,
        max_length=MAX_RECOVERY_PROOF_LENGTH,
        trim_whitespace=False,
        help_text="Only if the server's operator gave you one: during a flood of "
        "wrong passwords on your email, with it and your password the login skips "
        "the email's count. It works once, for 15 minutes, for at most 3 "
        "passwords; any other value makes this an ordinary login.",
    )


class PasswordSerializer(serializers.Serializer[Any]):
    """The caller's password, typed again."""

    password = serializers.CharField(
        write_only=True, max_length=MAX_PASSWORD_LENGTH, trim_whitespace=False
    )


class SignupSerializer(CredentialsSerializer):
    """A new account and the organization it owns, created together. The password
    needs at least 8 characters, not only digits, not a common one and not close to
    the email."""

    organization_name = serializers.CharField(max_length=MAX_ORGANIZATION_NAME_LENGTH)
    slug = serializers.CharField(
        max_length=MAX_SLUG_LENGTH,
        trim_whitespace=False,
        validators=[validate_slug],
        help_text=f"{MIN_SLUG_LENGTH} to {MAX_SLUG_LENGTH} lowercase letters, "
        "digits and single hyphens, starting with a letter. In every URL of the "
        "organization; it never changes.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return with_a_strong_password(attrs)


def with_a_strong_password(attrs: dict[str, Any]) -> dict[str, Any]:
    try:
        # AUTH_PASSWORD_VALIDATORS; the user lets it reject "password = my email".
        validate_password(attrs["password"], user=User(email=attrs["email"]))
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": exc.messages}) from exc
    return attrs


# Not sent with an invite: the invitee joins the invite's organization.
ORGANIZATION_FIELDS = ("organization_name", "slug")


class InviteSignupSerializer(CredentialsSerializer):
    """A new account that joins the organization of an invite, with the invite's
    role. The email must be the invite's; the password follows the rules of
    sign-up."""

    invite_token = serializers.CharField(
        max_length=MAX_TOKEN_LENGTH,
        trim_whitespace=False,
        help_text="The token of an invite, as its inviter handed it over. With it, "
        "no organization is created: leave out `organization_name` and `slug`.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        sent = [name for name in ORGANIZATION_FIELDS if name in self.initial_data]
        if sent:
            raise serializers.ValidationError(
                {name: ["Not allowed with invite_token."] for name in sent}
            )
        return with_a_strong_password(attrs)


class PasswordResetRequestSerializer(serializers.Serializer[Any]):
    """The email of the account whose password you forgot."""

    email = serializers.EmailField(max_length=254)


class PasswordResetConfirmSerializer(serializers.Serializer[Any]):
    """The token of a reset link and the new password, which follows the rules of
    sign-up."""

    token = serializers.CharField(
        max_length=MAX_RESET_TOKEN_LENGTH,
        trim_whitespace=False,
        help_text='The part of the mailed link after "token=". It works once, for '
        "30 minutes by default; only the newest link of an account works.",
    )
    password = serializers.CharField(
        write_only=True, max_length=MAX_PASSWORD_LENGTH, trim_whitespace=False
    )


# Documents the dict accounts.views.PasswordResetView answers; it shapes nothing.
class PasswordResetAskedSerializer(serializers.Serializer[Any]):
    """The request was taken; whether a mail went is never said."""

    detail = serializers.CharField()


class SignedUpSerializer(serializers.ModelSerializer[Membership]):
    """The new account, and the organization it now owns or the invite's it joined."""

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


# Documents the dict accounts.views.ReauthView builds; it shapes nothing.
class AccessTokenSerializer(serializers.Serializer[Any]):
    """An access token, to send as `Authorization: Bearer <access_token>`."""

    access_token = serializers.CharField(help_text="Send it as `Bearer <token>`.")
    token_type = serializers.ChoiceField(choices=["Bearer"])
    expires_in = serializers.IntegerField(
        help_text="Seconds the access token is valid for."
    )


# Documents the dict accounts.views.tokens_answer builds; it shapes nothing.
class TokenSerializer(AccessTokenSerializer):
    """An access token, to send as `Authorization: Bearer <access_token>`, and the
    refresh token that gets the next one."""

    refresh_token = serializers.CharField(
        help_text="Send it to `POST /token/refresh` for new tokens. It works once."
    )
    refresh_expires_in = serializers.IntegerField(
        help_text="Seconds the refresh token is valid for: until 30 days after the "
        "login, however often it is refreshed."
    )


class SessionSerializer(serializers.ModelSerializer[Session]):
    """One open session: a login, on one device or client, until it is ended."""

    current = serializers.SerializerMethodField(
        help_text="True for the session of the access token this request sent."
    )

    class Meta:
        model = Session
        fields = ["id", "label", "created_at", "last_used_at", "expires_at", "current"]
        read_only_fields = fields
        extra_kwargs = {
            "id": {"help_text": "Ends this session: `DELETE /me/sessions/<id>`."},
            "label": {
                "help_text": "The User-Agent the login was sent with, cut to 100 "
                "characters: which device or client it is."
            },
            "created_at": {"help_text": "The login."},
            "last_used_at": {
                "help_text": "The last login, refresh or password confirmation of it."
            },
            "expires_at": {
                "help_text": "30 days after the login: it ends then, however often "
                "it is refreshed."
            },
        }

    def get_current(self, session: Session) -> bool:
        return bool(session.pk == self.context["current"])


class AccountEventSerializer(serializers.ModelSerializer[AccountEvent]):
    """Something that happened to your account."""

    class Meta:
        model = AccountEvent
        fields = ["action", "address", "request_id", "at"]
        read_only_fields = fields
        extra_kwargs = {
            "action": {
                "help_text": "`login`, `login_failed` (a wrong password on "
                "`/login`), `logout` (one session or all), `refresh_reused` (a "
                "refresh token sent twice: the session was ended), `reauth` (the "
                "password confirmed), `reauth_failed` (a wrong password on "
                "`/reauth`, from one of your sessions), `recovery_issued` (the "
                "server's operator gave someone a recovery proof for your email), "
                "`recovery_login` (a login with that proof, after its `login`) or "
                "`password_reset` (a new password set with a mailed link: every "
                "session ended)."
            },
            "address": {
                "help_text": "The address it came from, as Pulse saw it (behind a "
                "proxy, the one it reported); null if that was not an address."
            },
            "request_id": {
                "help_text": "The `X-Request-ID` of the request, to quote in a "
                "report. A client may choose its own, so it proves nothing."
            },
            "at": {"help_text": "When it happened."},
        }


# DRF's LimitOffsetPagination.
class AccountEventPageSerializer(serializers.Serializer[Any]):
    """A page of your account events, newest first."""

    count = serializers.IntegerField(help_text="How many there are in all.")
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = AccountEventSerializer(many=True)
