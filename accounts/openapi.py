"""The OpenAPI description of /signup, /login, /token/refresh, /reauth, /logout,
/me/sessions, /me/activity and /me/mfa, of the Bearer token the other endpoints need, and of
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
    ConfirmCodeSerializer,
    EnrolmentSerializer,
    InviteSignupSerializer,
    LoginCodeSerializer,
    LoginRefusedSerializer,
    LoginSerializer,
    PasswordResetAskedSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    ReauthSerializer,
    RecoveryCodesSerializer,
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
    "even the right one waits until the minute ends. Or too many wrong codes for "
    "this account this hour, on any route: then even the right code waits until "
    "the hour ends. `Retry-After` says in how many seconds to try again.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)
CODE_THROTTLED = openapi.error(
    "Over the limit of this address on the routes that check a code, or too "
    "many wrong codes for this account this hour, on any route: then even the "
    "right code waits until the hour ends. `Retry-After` says in how many seconds "
    "to try again.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)
CODES_UNAVAILABLE = openapi.error(
    "Codes cannot be counted, or the second factor cannot be read, right now. Try "
    "again after `Retry-After` seconds.",
    unavailable="Rate limits cannot be counted right now; try again shortly.",
    unreadable="The second factor cannot be checked right now.",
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
            "Sign-ups cannot be counted, or organizations cannot be created, right "
            "now. Try again after `Retry-After` seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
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
        "password is still checked, and so is the limit per address.\n\n"
        "**An account with a second factor** gets no tokens here: the right "
        "password answers 401 `mfa_code_required` with a `challenge`. Send it with "
        "the code your authenticator app shows to `POST /login/mfa` within 5 "
        "minutes. A wrong password answers as for any account."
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
        401: OpenApiResponse(
            LoginRefusedSerializer,
            "An unknown email and a wrong password: the same answer. A wrong "
            "password with a recovery proof uses one of its 3 attempts. The right "
            "password of an account with a second factor: `mfa_code_required` and "
            "the challenge for `POST /login/mfa`; the answer is not cached.",
            openapi.examples(
                refused={"detail": "Invalid email or password."},
                code_required={
                    "detail": "Enter the code from your authenticator app.",
                    "code": "mfa_code_required",
                    "challenge": "cH4lL3nGe-made-by-the-server",
                },
            ),
        ),
        429: LOGIN_THROTTLED,
        503: openapi.error(
            "Logins cannot be counted right now, whatever the password; or the right "
            "password of an account with a second factor, while the challenge cannot "
            "be stored. Try again after `Retry-After` seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
            challenge_unstored="Logins with a second factor cannot be completed right now; "
            "try again shortly.",
        ),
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

login_mfa = extend_schema(
    operation_id="login_mfa",
    summary="Log in, second step: tokens for a challenge and a code",
    description=(
        "For an account with a second factor, after `POST /login` answered 401 "
        "`mfa_code_required`: the `challenge` it answered, and the 6 digits your "
        "authenticator app shows, or one of your recovery codes. Answers the tokens "
        "`POST /login` answers for other accounts; this session counts as proven, "
        "and the access token as a recent code (as after `POST /reauth`).\n\n"
        "A challenge works once and for 5 minutes. A wrong code leaves it usable; "
        "`mfa_challenge_expired` means log in again. Wrong codes are counted for the "
        "account for the hour, on every route that checks one: over the limit, "
        "even the right code waits for the next hour."
    ),
    tags=["accounts"],
    auth=[],
    request=LoginCodeSerializer,
    parameters=[NO_STORE, openapi.RETRY_AFTER],
    responses={
        200: TokenSerializer,
        400: openapi.field_errors(
            "A field is missing, or `code` is neither 6 digits nor a recovery code.",
            not_a_code={
                "code": ["Enter the 6 digits your app shows, or a recovery code."]
            },
        ),
        401: openapi.coded_error(
            "A wrong code, or a challenge that no longer works: used, older than 5 "
            "minutes, or made before the password changed or the second factor was "
            "removed or replaced.",
            wrong_code=("Wrong code.", "invalid_mfa_code"),
            expired=("This login has expired: log in again.", "mfa_challenge_expired"),
        ),
        429: CODE_THROTTLED,
        503: openapi.error(
            "Codes cannot be counted, the challenge cannot be read, or the second "
            "factor cannot be read, right now. Try again after `Retry-After` seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
            challenge_unreadable="Logins with a second factor cannot be completed "
            "right now; try again shortly.",
            unreadable="The second factor cannot be checked right now.",
        ),
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={"challenge": "cH4lL3nGe-made-by-the-server", "code": "492039"},
        ),
        OpenApiExample(
            "A recovery code",
            request_only=True,
            value={"challenge": "cH4lL3nGe-made-by-the-server", "code": "k7m2p-9xq4r"},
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
        503: openapi.error(
            "The limits cannot be counted, or the mail cannot be queued, right now. "
            "Try again after `Retry-After` seconds.",
            unavailable="Rate limits cannot be counted right now; try again shortly.",
            not_queued="The mail cannot be queued right now; try again shortly.",
        ),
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
        "Once you have set up a second factor, send `code` too: the 6 digits your "
        "app shows, or a recovery code, which then stops working. A right code "
        "also proves the second factor for this session, which actions only "
        "owners and admins take need. The password is checked first: a wrong one "
        "answers `invalid_password` whatever the code.\n\n"
        "Limited per address with `/login`, and per session: after too many "
        "wrong passwords on this session in a minute, 429 until the minute ends, "
        "even with the right one. Wrong passwords on `/login` do not count here. "
        "Each wrong password is a `reauth_failed` account event. Wrong codes are "
        "counted per account for the hour, with those of every other route, and "
        "each is an `mfa_code_failed` account event."
    ),
    tags=["accounts"],
    request=ReauthSerializer,
    parameters=[NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={
        200: AccessTokenSerializer,
        400: openapi.field_errors(
            "The password is missing, blank, or too long to be one; or the account "
            "has a second factor and `code` is missing or is no code.",
            missing={"password": ["This field is required."]},
            code_missing={"code": ["Required for an account with a second factor."]},
        ),
        401: openapi.UNAUTHORIZED,
        403: openapi.coded_error(
            "Not this account's password, or not a code the second factor "
            "accepts now (a code already used is refused too).",
            invalid_password=("Wrong password.", "invalid_password"),
            invalid_mfa_code=("Wrong code.", "invalid_mfa_code"),
        ),
        429: REAUTH_THROTTLED,
        503: CODES_UNAVAILABLE,
    },
    examples=[
        OpenApiExample(
            "Acme",
            request_only=True,
            value={"password": "a long passphrase only Acme knows"},
        ),
        OpenApiExample(
            "With a second factor",
            request_only=True,
            value={"password": "a long passphrase only Acme knows", "code": "492039"},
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

SECRET_NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps the secret.", 201
)
CODES_NO_STORE = openapi.response_header(
    "Cache-Control", "`no-store`: no cache keeps the codes.", 200
)
RECOVERY_CODES_EXAMPLE = {
    "recovery_codes": [
        "k7m2p-x9qrt",
        "a4fhz-2nwcv",
        "t8ybe-q3jsd",
        "m6upx-7gkha",
        "c2rvn-w5ety",
        "h9dzq-4mbsp",
        "e3wka-8ftxu",
        "p5nqg-6vjcr",
        "z7xhm-2sbye",
        "u4tcd-9rkwn",
    ]
}
SECOND_FACTOR_TEXT = (
    "A second factor is a TOTP authenticator app, with ten single-use recovery "
    "codes for when the phone is not at hand. Owners and admins need one for the "
    "actions only they take; anyone may set one up."
)

me_mfa_create = extend_schema(
    operation_id="me_mfa_create",
    summary="Set up or replace your second factor: a new secret for your app",
    description=(
        f"{SECOND_FACTOR_TEXT}\n\n"
        "Answers a new TOTP secret, and the same as an `otpauth://` URI to show as "
        "a QR code: shown this once. Add it to your app, then send the code the app "
        "shows to `POST /me/mfa/confirm`; until then nothing changes. Asked again "
        "before confirming, it answers a new secret and the first stops working. "
        "With a factor already confirmed, this starts its replacement (a new "
        "phone): the old factor and its recovery codes keep working until the new "
        "one is confirmed. No request body.\n\n"
        "Needs your password typed in the last 5 minutes: right after `POST "
        "/login`, or confirm it with `POST /reauth`; with a factor, also a code "
        "from it or a recovery code, in the same `POST /reauth`."
    ),
    tags=["accounts"],
    request=None,
    parameters=[SECRET_NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={
        201: EnrolmentSerializer,
        **openapi.TOKEN_ERRORS,
        403: REAUTH_REQUIRED,
    },
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[201],
            value={
                "secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                "otpauth_uri": "otpauth://totp/Pulse:owner%40acme.example?secret="
                "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Pulse",
            },
        ),
    ],
)

me_mfa_confirm = extend_schema(
    operation_id="me_mfa_confirm",
    summary="Confirm your second factor: its first code",
    description=(
        "Confirms the secret `POST /me/mfa` answered with the code your app shows "
        "for it, and answers ten recovery codes: shown this once. A factor confirmed "
        "before is replaced: it and its recovery codes stop working, the account is "
        "mailed, and its other sessions confirm with a code of the new one before "
        "acting as an owner or admin or taking an action that needs a recent "
        "password. Confirming a replacement needs what starting it did: your "
        "password and a code of the old factor or a recovery code, typed in the last "
        "5 minutes. This session is "
        "then proven: the actions only owners and admins take work from it. Actions "
        "that need a recent password then also need a recent code: confirm both "
        "with `POST /reauth`.\n\n"
        "A wrong code confirms nothing and is an `mfa_code_failed` account event. "
        "Codes are counted per account for the hour, with those of every other "
        "route, and per address."
    ),
    tags=["accounts"],
    request=ConfirmCodeSerializer,
    parameters=[CODES_NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={
        200: RecoveryCodesSerializer,
        400: openapi.field_errors(
            "The code is missing, not 6 digits, or not the one the app shows now.",
            wrong_code={"code": ["Wrong code: enter the one your app shows now."]},
            not_a_code={"code": ["Enter the 6 digits your app shows."]},
        ),
        401: openapi.UNAUTHORIZED,
        403: REAUTH_REQUIRED,
        404: openapi.error(
            "No secret waiting to be confirmed: start with `POST /me/mfa`.",
            not_found="Not found.",
        ),
        429: CODE_THROTTLED,
        503: CODES_UNAVAILABLE,
    },
    examples=[
        OpenApiExample("Acme", request_only=True, value={"code": "492039"}),
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value=RECOVERY_CODES_EXAMPLE,
        ),
    ],
)

me_mfa_destroy = extend_schema(
    operation_id="me_mfa_destroy",
    summary="Remove your second factor",
    description=(
        "Deletes your second factor and its recovery codes, and ends every other "
        "session of yours: one that proved the factor is not trusted any more. "
        "This session goes on, no longer proven. No request body.\n\n"
        "Owners and admins keep theirs: 409 `mfa_required_for_role` while you hold "
        "either role in any organization: `POST /me/mfa` moves it to a new phone. "
        "A phone lost with every recovery code is reset by the server's operator "
        "after checking it is you.\n\n"
        "Needs your password and a code typed in the last 5 minutes: confirm both "
        "with `POST /reauth`."
    ),
    tags=["accounts"],
    request=None,
    parameters=openapi.TOKEN_PARAMETERS,
    responses={
        204: OpenApiResponse(description="Removed. No body."),
        **openapi.TOKEN_ERRORS,
        403: REAUTH_REQUIRED,
        404: openapi.error("No second factor is set up.", not_found="Not found."),
        409: openapi.coded_error(
            "You are owner or admin of an organization.",
            mfa_required_for_role=(
                "Your role in an organization needs a second factor: it cannot be "
                "removed while you hold it.",
                "mfa_required_for_role",
            ),
        ),
    },
)

me_mfa_recovery_codes = extend_schema(
    operation_id="me_mfa_recovery_codes",
    summary="New recovery codes in place of the old ones",
    description=(
        "Answers ten new recovery codes, shown this once; every old one stops "
        "working, used or not. No request body.\n\n"
        "Needs your password and a code typed in the last 5 minutes: confirm both "
        "with `POST /reauth`."
    ),
    tags=["accounts"],
    request=None,
    parameters=[CODES_NO_STORE, *openapi.TOKEN_PARAMETERS],
    responses={
        200: RecoveryCodesSerializer,
        **openapi.TOKEN_ERRORS,
        403: REAUTH_REQUIRED,
        404: openapi.error("No second factor is set up.", not_found="Not found."),
    },
    examples=[
        OpenApiExample(
            "Acme",
            response_only=True,
            status_codes=[200],
            value=RECOVERY_CODES_EXAMPLE,
        ),
    ],
)
