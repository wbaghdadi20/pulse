"""The OpenAPI description of /signup, /login, /token/refresh, /reauth, /logout,
/me/sessions and /me/activity, of the Bearer token the other endpoints need, and of
the 403 of every action that needs a recent password."""

from typing import Any

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from orgs.openapi import ACME_ID

from .serializers import (
    AccessTokenSerializer,
    AccountEventPageSerializer,
    InviteSignupSerializer,
    LoginSerializer,
    PasswordResetAskedSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PasswordSerializer,
    RefreshSerializer,
    SessionSerializer,
    SignedUpSerializer,
    SignupSerializer,
    TokenSerializer,
)


class BearerAuthentication(OpenApiAuthenticationExtension):
    """JWTAuthentication as the scheme `bearerAuth`: Swagger UI's Authorize sends it."""

    target_class = "accounts.authentication.JWTAuthentication"
    name = "bearerAuth"

    def get_security_definition(self, auto_schema: AutoSchema) -> dict[str, Any]:
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": "The `access_token` from `POST /login` or `POST /token/refresh`.",
        }


AUTH_THROTTLED = openapi.error(
    "Over the limit of `/login`, `/reauth` and `/signup` together. `Retry-After` "
    "says in how many seconds to try again.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)
LOGIN_THROTTLED = openapi.error(
    "Over the limit of `/login`, `/reauth` and `/signup` together from this "
    "address, whatever the body holds. Or too many wrong passwords for this email "
    "this minute, from any address: then even the right one waits, unless it comes "
    "with a live `recovery_proof`. `Retry-After` says in how many seconds to try "
    "again, at the latest the next minute.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)
REAUTH_THROTTLED = openapi.error(
    "Over the limit of `/login`, `/reauth` and `/signup` together from this "
    "address, or too many wrong passwords for this session this minute: then "
    "even the right one waits. `Retry-After` says in how many seconds to try "
    "again, at the latest the next minute.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)

REAUTH_REQUIRED = openapi.coded_error(
    openapi.REAUTH_REQUIRED_TEXT, reauth_required=openapi.REAUTH_REQUIRED
)

# Either body: a new organization, or an invite's.
SIGNUP_REQUEST = PolymorphicProxySerializer(
    component_name="SignupOrInvite",
    serializers=[SignupSerializer, InviteSignupSerializer],
    resource_type_field_name=None,
)

signup = extend_schema(
    operation_id="signup",
    summary="Sign up: an account with an invite's token, or with a new organization",
    description=(
        "With `invite_token`, it creates your account and makes you a member of the "
        "invite's organization with the invite's role, in no team. The invitation "
        "an operator gives a new organization's first owner makes you its owner. "
        "The email must be the invite's. A token that is unknown, used, revoked or "
        "expired, or for another email, answers the same `400`: it never says "
        "which. Someone with an account accepts the invite instead "
        "(`POST /invites/accept`).\n\n"
        "Without `invite_token`, sign-up is closed by default: `403` "
        "`signup_closed`, whatever valid JSON body it holds. Where the operator "
        "opened it, it creates your account and an organization with you as its "
        "owner, together: both, or neither. The slug is in every URL of the "
        "organization and never changes.\n\n"
        "Then `POST /login` with the same email and password."
    ),
    tags=["accounts"],
    auth=[],
    request=SIGNUP_REQUEST,
    parameters=[openapi.RETRY_AFTER],
    responses={
        201: SignedUpSerializer,
        400: openapi.field_errors(
            "A field is missing or refused, the password too weak among them; the "
            "invite does not work; or `organization_name` or `slug` was sent with "
            "`invite_token`.",
            reserved_slug={"slug": ["This slug is reserved."]},
            weak_password={"password": ["This password is too common."]},
            invite_not_valid={"invite_token": ["This invite is not valid."]},
            organization_with_invite={"slug": ["Not allowed with invite_token."]},
        ),
        403: openapi.coded_error(
            "No `invite_token`, and sign-up is closed on this installation: an "
            "operator creates organizations and invites their first owner.",
            signup_closed=(
                "Sign-up is closed: join with an invitation.",
                "signup_closed",
            ),
        ),
        409: openapi.error(
            "The email has an account, or the slug is taken.",
            email_taken="An account with this email already exists.",
            slug_taken='The slug "acme" is taken.',
        ),
        429: AUTH_THROTTLED,
        503: openapi.error(
            "Organizations cannot be created right now. Try again after "
            "`Retry-After` seconds.",
            busy="Organizations cannot be created right now. Try again shortly.",
            deploying="Signup is unavailable for a moment. Try again shortly.",
        ),
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={
                "email": "owner@acme.example",
                "password": "a long passphrase only Acme knows",
                "organization_name": "Acme",
                "slug": "acme",
            },
        ),
        OpenApiExample(
            "Invited to Acme",
            request_only=True,
            value={
                "email": "new.dev@acme.example",
                "password": "a long passphrase only the new developer knows",
                "invite_token": "k9Vb...",
            },
        ),
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[201],
            value={
                "id": 1,
                "email": "owner@acme.example",
                "created_at": "2026-11-25T09:00:00Z",
                "organization": {
                    "organization_id": ACME_ID,
                    "slug": "acme",
                    "name": "Acme",
                    "role": "owner",
                },
            },
        ),
        OpenApiExample(
            "Invited to Acme",
            response_only=True,
            status_codes=[201],
            value={
                "id": 4,
                "email": "new.dev@acme.example",
                "created_at": "2026-12-03T10:00:00Z",
                "organization": {
                    "organization_id": ACME_ID,
                    "slug": "acme",
                    "name": "Acme",
                    "role": "member",
                },
            },
        ),
    ],
)

TOKENS_EXAMPLE = {
    "access_token": "eyJ...",
    "token_type": "Bearer",
    "expires_in": 900,
    "refresh_token": "r3fr...",
    "refresh_expires_in": 2592000,
}
NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps the tokens.", 200
)
PERSONAL_NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps your sessions or activity.", 200
)

login = extend_schema(
    operation_id="login",
    summary="Log in: tokens for an email and password",
    description=(
        "Opens a session of 30 days and answers its first tokens. Send the access "
        "token on every other call as `Authorization: Bearer <access_token>`; on "
        "`/docs`, paste it into Authorize. It is valid for `expires_in` seconds, 15 "
        "minutes unless the server is set otherwise. Before it expires, send the "
        "refresh token to `POST /token/refresh` for new ones. The session ends 30 "
        "days after this login however often it is refreshed: then log in again.\n\n"
        "While someone sends wrong passwords for your email, every login for it "
        "answers 429 until the minute ends, the right password included. If that "
        "keeps you out, the server's operator can give you a `recovery_proof`, "
        "after checking it is you: send it with your email and password. The "
        "password is still checked, and so is the limit per address."
    ),
    tags=["accounts"],
    auth=[],
    request=LoginSerializer,
    parameters=[NO_STORE, openapi.RETRY_AFTER],
    responses={
        200: TokenSerializer,
        400: openapi.field_errors(
            "A field is missing or not an email, or `recovery_proof` is blank or "
            "too long.",
            not_an_email={"email": ["Enter a valid email address."]},
        ),
        401: openapi.error(
            "An unknown email and a wrong password: the same answer. A wrong "
            "password with a recovery proof uses one of its 3 attempts.",
            refused="Invalid email or password.",
        ),
        429: LOGIN_THROTTLED,
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={
                "email": "owner@acme.example",
                "password": "a long passphrase only Acme knows",
            },
        ),
        OpenApiExample(
            "With a recovery proof",
            request_only=True,
            value={
                "email": "owner@acme.example",
                "password": "a long passphrase only Acme knows",
                "recovery_proof": "pr00f...",
            },
        ),
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value=TOKENS_EXAMPLE,
        ),
    ],
)

token_refresh = extend_schema(
    operation_id="token_refresh",
    summary="Refresh: new tokens for a refresh token",
    description=(
        "Answers a new access token and a new refresh token, as `POST /login` does; "
        "the refresh token sent stops working. No access token is needed. The "
        "session still ends 30 days after its login, and `refresh_expires_in` "
        "counts down to it.\n\n"
        "**Refresh one at a time, and keep only the newest refresh token.** A "
        "refresh token sent a second time is taken for a stolen copy: the session "
        "ends, for whoever holds its tokens, and the answer is 401. Two refreshes "
        "at once with the same token, or a lost answer refreshed again, do that "
        "too: log in again. A 401 here is always the same answer."
    ),
    tags=["accounts"],
    auth=[],
    request=RefreshSerializer,
    parameters=[NO_STORE, openapi.RETRY_AFTER],
    responses={
        200: TokenSerializer,
        400: openapi.field_errors(
            "The refresh token is missing, blank, or too long to be one.",
            missing={"refresh_token": ["This field is required."]},
        ),
        401: openapi.error(
            "Unknown, expired, used before, or of a session that ended: one "
            "answer. A token used before also ends its session.",
            refused="Invalid or expired refresh token.",
        ),
        429: openapi.THROTTLED,
    },
    examples=[
        OpenApiExample("Acme", request_only=True, value={"refresh_token": "r3fr..."}),
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value={
                **TOKENS_EXAMPLE,
                "refresh_token": "n3xt...",
                "refresh_expires_in": 2591100,
            },
        ),
    ],
)

MAIL_OFF = openapi.error(
    "Pulse sends no mail: password reset does not exist on this server. Ask its "
    "operator for a recovery proof instead.",
    not_found="Not found.",
)
COUNTS_UNAVAILABLE = openapi.error(
    "The limits cannot be counted right now. Try again after `Retry-After` seconds.",
    unavailable="Rate limits cannot be counted right now; try again shortly.",
)

password_reset = extend_schema(
    operation_id="password_reset",
    summary="Forgot your password: mail a reset link",
    description=(
        "Mails a link to set a new password to the account with this email, if "
        "there is one that can log in. The answer is the same `202` whether or not "
        "there is: it never says which. The link works once, for 30 minutes by "
        "default; "
        "asking again replaces it, so only the newest mailed link works.\n\n"
        "At most 3 requests an hour for one email by default, counted for every email asked "
        "about, and the per-address limit of `/login`, counted apart. Over either, "
        "the answer is still `202` and no mail goes.\n\n"
        "Only while Pulse sends mail; otherwise `404`, and the server's operator can "
        "give you a recovery proof instead."
    ),
    tags=["accounts"],
    auth=[],
    request=PasswordResetRequestSerializer,
    parameters=[openapi.RETRY_AFTER],
    responses={
        202: PasswordResetAskedSerializer,
        400: openapi.field_errors(
            "The email is missing, not an email, or too long.",
            not_an_email={"email": ["Enter a valid email address."]},
        ),
        404: MAIL_OFF,
        503: COUNTS_UNAVAILABLE,
    },
    examples=[
        OpenApiExample("Bob", request_only=True, value={"email": "bob@acme.example"}),
        OpenApiExample(
            "Asked",
            response_only=True,
            status_codes=[202],
            value={"detail": "If an account exists, a mail was sent."},
        ),
    ],
)

password_reset_confirm = extend_schema(
    operation_id="password_reset_confirm",
    summary="Set a new password with a reset link",
    description=(
        "Sets the account's new password with the token of a mailed reset link "
        "(the part after `token=`). The password follows the rules of sign-up. "
        "Every session of the account ends at once: its refresh tokens and access "
        "tokens stop working, on every device. Then `POST /login` with the new "
        "password. A mail tells the account's address that the password changed.\n\n"
        "A token that is unknown, used, replaced by a newer link, or past its 30 "
        "minutes answers the same `400`. A password the rules refuse leaves the "
        "link working until it expires.\n\n"
        "Only while Pulse sends mail; otherwise `404`."
    ),
    tags=["accounts"],
    auth=[],
    request=PasswordResetConfirmSerializer,
    parameters=[openapi.RETRY_AFTER],
    responses={
        204: None,
        400: openapi.field_errors(
            "A field is missing or too long, the link does not work, or the "
            "password is too weak.",
            link_not_valid={"token": ["This link is not valid any more."]},
            weak_password={"password": ["This password is too common."]},
        ),
        404: MAIL_OFF,
        429: openapi.error(
            "Over this route's limit from this address. `Retry-After` says in how "
            "many seconds to try again.",
            throttled="Request was throttled. Expected available in 42 seconds.",
        ),
        503: COUNTS_UNAVAILABLE,
    },
    examples=[
        OpenApiExample(
            "Bob",
            request_only=True,
            value={"token": "r3s3t...", "password": "a new long passphrase"},
        ),
    ],
)

reauth = extend_schema(
    operation_id="reauth",
    summary="Confirm your password: a token for sensitive actions",
    description=(
        "Answers a new access token of this session that allows, for 5 minutes, "
        "the actions that answer 403 `reauth_required` without it, such as "
        "`POST /logout/all`. A password login allows them for 5 minutes too; a "
        "token from `POST /token/refresh` never does. The session, its refresh "
        "token and its 30-day end do not change. Use the new token from now on; "
        "the old one keeps working until it expires.\n\n"
        "Limited per address with `/login`, and per session: after too many "
        "wrong passwords on this session in a minute, 429 until the minute ends, "
        "even with the right one. Wrong passwords on `/login` do not count here. "
        "Each wrong password is a `reauth_failed` account event."
    ),
    tags=["accounts"],
    request=PasswordSerializer,
    parameters=[NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={
        200: AccessTokenSerializer,
        400: openapi.field_errors(
            "The password is missing, blank, or too long to be one.",
            missing={"password": ["This field is required."]},
        ),
        401: openapi.UNAUTHORIZED,
        403: openapi.coded_error(
            "Not this account's password.",
            invalid_password=("Wrong password.", "invalid_password"),
        ),
        429: REAUTH_THROTTLED,
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={"password": "a long passphrase only Acme knows"},
        ),
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value={"access_token": "eyJ...", "token_type": "Bearer", "expires_in": 900},
        ),
    ],
)

logout = extend_schema(
    operation_id="logout",
    summary="Log out: end this session",
    description=(
        "Ends the session of the access token sent: that token and the session's "
        "refresh token stop working from the next request on, in every server "
        "process. Your other sessions go on. No request body. Sent again with the "
        "same token, the answer is 401."
    ),
    tags=["accounts"],
    request=None,
    parameters=openapi.TOKEN_PARAMETERS,
    responses={
        204: OpenApiResponse(description="Logged out. No body."),
        **openapi.TOKEN_ERRORS,
    },
)

logout_all = extend_schema(
    operation_id="logout_all",
    summary="Log out everywhere: end every session",
    description=(
        "Ends every session you have, this one included: every device and client "
        "has to log in again. Their access and refresh tokens stop working from "
        "the next request on. Nobody else's session is touched. No request body.\n\n"
        "Needs your password typed in the last 5 minutes: right after `POST "
        "/login`, or confirm it with `POST /reauth`."
    ),
    tags=["accounts"],
    request=None,
    parameters=openapi.TOKEN_PARAMETERS,
    responses={
        204: OpenApiResponse(description="Every session ended. No body."),
        **openapi.TOKEN_ERRORS,
        403: REAUTH_REQUIRED,
    },
)

ONE_SESSION = {
    "id": "5f0c6a2e-8b1d-4c3a-9e7f-2a4b6c8d0e1f",
    "label": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",
    "created_at": "2026-11-20T08:00:00Z",
    "last_used_at": "2026-11-25T09:00:00Z",
    "expires_at": "2026-12-20T08:00:00Z",
    "current": True,
}

me_sessions_list = extend_schema(
    operation_id="me_sessions_list",
    summary="List your sessions",
    description=(
        "Every session of yours that is still open, the most recently used first: "
        "one per login, on a device or client: at most 10, besides those used "
        "within an access token's lifetime, and never more than 20. `current` "
        "marks the "
        "session of the access token sent. Not paginated. A session you do not "
        "recognise can be ended with `DELETE /me/sessions/<id>`."
    ),
    tags=["accounts"],
    parameters=[PERSONAL_NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={200: SessionSerializer(many=True), **openapi.TOKEN_ERRORS},
    examples=[
        OpenApiExample(
            "a laptop",
            response_only=True,
            # A list answer: drf-spectacular puts the example in a list itself.
            value=ONE_SESSION,
        ),
    ],
)

SESSION_ID = OpenApiParameter(
    "session_id",
    OpenApiTypes.UUID,
    OpenApiParameter.PATH,
    description="The session's `id`, from `GET /me/sessions`.",
)

me_sessions_destroy = extend_schema(
    operation_id="me_sessions_destroy",
    summary="End one of your sessions",
    description=(
        "Ends the session: its access and refresh tokens stop working from the "
        "next request on. It may be the current one, which logs you out. For a "
        "lost or stolen device: find it in `GET /me/sessions` and end it.\n\n"
        "Ending a session other than the current one needs your password typed "
        "in the last 5 minutes: right after `POST /login`, or confirm it with "
        "`POST /reauth`. Without it, any other id answers 403 `reauth_required`, "
        "before it is looked up. Ending the current one needs only its token."
    ),
    tags=["accounts"],
    parameters=[SESSION_ID, *openapi.TOKEN_PARAMETERS],
    responses={
        204: OpenApiResponse(description="Ended. No body."),
        **openapi.TOKEN_ERRORS,
        403: REAUTH_REQUIRED,
        404: openapi.error(
            "No open session of yours has this id: unknown, ended (logged out or "
            "expired), or someone else's, one answer.",
            not_found="Not found.",
        ),
    },
)

ACTIVITY_LIMIT = openapi.limit_parameter("Events")
ACTIVITY_OFFSET = openapi.offset_parameter("newest first")

me_activity_list = extend_schema(
    operation_id="me_activity_list",
    summary="Your account's activity",
    description=(
        "What happened to your account, newest first, whichever organization you "
        "were working in: logins, wrong passwords, logouts, confirmations of your "
        "password, and refresh tokens sent twice, which ended a session. Each "
        "with the address it came from and its request id. Only yours. A daily "
        "task deletes events more than 90 days old. A "
        "`login_failed` you did not make means someone is guessing your password; "
        "a `reauth_failed`, that someone holding one of your sessions is; a "
        "`login` you did not make, that someone has it: find that session in "
        "`GET /me/sessions` and end it, after `POST /reauth` if your password was "
        "typed more than 5 minutes ago. Follow `next` until it is null."
    ),
    tags=["accounts"],
    parameters=[
        PERSONAL_NO_STORE,
        *openapi.TOKEN_PARAMETERS,
        ACTIVITY_LIMIT,
        ACTIVITY_OFFSET,
    ],
    responses={200: AccountEventPageSerializer, **openapi.TOKEN_ERRORS},
    examples=[
        OpenApiExample(
            "a wrong password, then a login",
            response_only=True,
            value={
                "count": 2,
                "next": None,
                "previous": None,
                "results": [
                    {
                        "action": "login",
                        "address": "192.0.2.10",
                        "request_id": "7f9d2c4e-1b3a-4e5f-8a6b-9c0d1e2f3a4b",
                        "at": "2026-11-25T09:00:05Z",
                    },
                    {
                        "action": "login_failed",
                        "address": "192.0.2.10",
                        "request_id": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                        "at": "2026-11-25T09:00:00Z",
                    },
                ],
            },
        ),
    ],
)
