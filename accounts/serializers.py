from typing import Any

from drf_spectacular.utils import extend_schema_serializer
from rest_framework import serializers

from core.openapi import SOMETIMES_ABSENT
from orgs.models import NAME_MAX_LENGTH as MAX_ORGANIZATION_NAME_LENGTH
from orgs.models import Membership
from orgs.serializers import MAX_TOKEN_LENGTH, MembershipSerializer
from orgs.slugs import MAX_LENGTH as MAX_SLUG_LENGTH
from orgs.slugs import MIN_LENGTH as MIN_SLUG_LENGTH
from orgs.slugs import validate_slug

from . import mfa, passwords
from .models import AccountEvent, Session

# Hashing cost grows with the input, so a password has a ceiling as well as a floor.
MAX_PASSWORD_LENGTH = 128
# A refresh token, or a recovery proof, is 43 characters; anything far longer is not
# one.
MAX_REFRESH_TOKEN_LENGTH = 128
MAX_RECOVERY_PROOF_LENGTH = 128
# A reset link's token is 43 characters.
MAX_RESET_TOKEN_LENGTH = 128
# A code is 6 digits or a recovery code of 10 characters, give or take spaces and
# dashes.
MAX_CODE_LENGTH = 32
MAX_CHALLENGE_LENGTH = 128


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


class CodeField(serializers.CharField):
    """A second factor's code: the 6 digits an authenticator app shows, or, where
    `recovery` allows it, a recovery code. Spaces and dashes are ignored, and a
    recovery code's case. Answers the code normalized."""

    def __init__(self, *, recovery: bool = True, **kwargs: Any) -> None:
        self.recovery = recovery
        super().__init__(max_length=MAX_CODE_LENGTH, write_only=True, **kwargs)

    def to_internal_value(self, data: Any) -> str:
        code = mfa.normalized(super().to_internal_value(data))
        if mfa.is_totp_shaped(code):
            return code
        if self.recovery and mfa.is_recovery_shaped(code):
            return code
        if self.recovery:
            raise serializers.ValidationError(
                "Enter the 6 digits your app shows, or a recovery code."
            )
        raise serializers.ValidationError("Enter the 6 digits your app shows.")


class ReauthSerializer(PasswordSerializer):
    """The caller's password, typed again, and for an account with a second factor
    a code."""

    code = CodeField(
        required=False,
        help_text="Required once a second factor is set up: the 6 digits your "
        "authenticator app shows, or one of your recovery codes, which then stops "
        "working. Checked for its shape whenever it is sent.",
    )


class LoginCodeSerializer(serializers.Serializer[Any]):
    """The second step of a login: the challenge /login answered, and a code."""

    challenge = serializers.CharField(
        write_only=True,
        max_length=MAX_CHALLENGE_LENGTH,
        help_text="What `POST /login` answered with `mfa_code_required`.",
    )
    code = CodeField(
        help_text="The 6 digits your authenticator app shows, or one of your "
        "recovery codes, which then stops working."
    )


# Documents /login's 401s; it shapes nothing.
@extend_schema_serializer(extensions={SOMETIMES_ABSENT: ["code", "challenge"]})
class LoginRefusedSerializer(serializers.Serializer[Any]):
    """A login refused, or waiting for its second factor's code."""

    detail = serializers.CharField()
    code = serializers.CharField(
        required=False,
        help_text="`mfa_code_required` when the password was right and the account "
        "has a second factor; absent otherwise.",
    )
    challenge = serializers.CharField(
        required=False,
        help_text="With `mfa_code_required`: send it to `POST /login/mfa` with a "
        "code, within 5 minutes.",
    )


class ConfirmCodeSerializer(serializers.Serializer[Any]):
    """The first code the authenticator app shows for the new secret."""

    code = CodeField(recovery=False, help_text="The 6 digits your app shows now.")


# Documents the dict accounts.views.MyMfaView builds; it shapes nothing.
class EnrolmentSerializer(serializers.Serializer[Any]):
    """A new second factor waiting for its first code. Shown this once."""

    secret = serializers.CharField(
        help_text="The TOTP secret, base32: type it into an authenticator app that "
        "cannot read `otpauth_uri`."
    )
    otpauth_uri = serializers.CharField(
        help_text="The same secret as an `otpauth://` URI: shown as a QR code, an "
        "authenticator app reads it."
    )


# Documents the dict accounts.views.recovery_codes_answer builds; it shapes nothing.
class RecoveryCodesSerializer(serializers.Serializer[Any]):
    """Ten single-use codes, each standing in for the app once. Shown this once."""

    recovery_codes = serializers.ListField(
        child=serializers.CharField(),
        help_text="Keep them where your phone is not. Each works once, in place of "
        "the app's code; asking for new ones ends the old ones.",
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
    if refused := passwords.refusals(attrs["password"], attrs["email"]):
        raise serializers.ValidationError({"password": refused})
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
        help_text="Seconds until 30 days after the login, however often it is "
        "refreshed. The refresh token stops working sooner if the session is not "
        "used for 7 days."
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
                "help_text": "The last login, refresh or password confirmation of "
                "it. The session ends 7 days after it, if that is before "
                "`expires_at`."
            },
            "expires_at": {
                "help_text": "30 days after the login: it ends then at the latest, "
                "however often it is refreshed."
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
                "`/reauth`, from one of your sessions), `reauth_session_ended` (10 "
                "wrong ones in a row there: the session was ended), "
                "`recovery_issued` (the "
                "server's operator gave someone a recovery proof for your email), "
                "`recovery_login` (a login with that proof, after its `login`), "
                "`password_reset` (a new password set with a mailed link: every "
                "session ended), `mfa_enrolled` (a second factor set up), "
                "`mfa_replaced` (it moved to a new phone: the old one and its "
                "recovery codes stopped working), "
                "`mfa_removed` (it was removed: every other session ended), "
                "`mfa_code_required` (the right password on `/login`: a code is "
                "next), `mfa_code_failed` (a wrong code), `mfa_recovery_code_used`, "
                "`mfa_recovery_codes_replaced` or `mfa_reset_by_operator` (the "
                "server's operator removed your second factor: every session "
                "ended)."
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
