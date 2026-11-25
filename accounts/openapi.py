"""The OpenAPI description of /signup, /login and /token/refresh, and of the Bearer
token the other endpoints need."""

from typing import Any

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.utils import OpenApiExample, extend_schema

from core import openapi
from orgs.openapi import ACME_ID

from .serializers import (
    CredentialsSerializer,
    RefreshSerializer,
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
    "Over the limit of `/login` and `/signup` together. `Retry-After` says in how "
    "many seconds to try again.",
    throttled="Request was throttled. Expected available in 42 seconds.",
)

signup = extend_schema(
    operation_id="signup",
    summary="Sign up: an account and its organization",
    description=(
        "Creates your account and an organization with you as its owner, together: "
        "both, or neither. The slug is in every URL of the organization and never "
        "changes. Then `POST /login` with the same email and password."
    ),
    tags=["accounts"],
    auth=[],
    request=SignupSerializer,
    parameters=[openapi.RETRY_AFTER],
    responses={
        201: SignedUpSerializer,
        400: openapi.field_errors(
            "A field is missing or refused, the password too weak among them.",
            reserved_slug={"slug": ["This slug is reserved."]},
            weak_password={"password": ["This password is too common."]},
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

login = extend_schema(
    operation_id="login",
    summary="Log in: tokens for an email and password",
    description=(
        "Opens a session of 30 days and answers its first tokens. Send the access "
        "token on every other call as `Authorization: Bearer <access_token>`; on "
        "`/docs`, paste it into Authorize. It is valid for `expires_in` seconds, 15 "
        "minutes unless the server is set otherwise. Before it expires, send the "
        "refresh token to `POST /token/refresh` for new ones. The session ends 30 "
        "days after this login however often it is refreshed: then log in again."
    ),
    tags=["accounts"],
    auth=[],
    request=CredentialsSerializer,
    parameters=[NO_STORE, openapi.RETRY_AFTER],
    responses={
        200: TokenSerializer,
        400: openapi.field_errors(
            "A field is missing or not an email.",
            not_an_email={"email": ["Enter a valid email address."]},
        ),
        401: openapi.error(
            "An unknown email and a wrong password: the same answer.",
            refused="Invalid email or password.",
        ),
        429: AUTH_THROTTLED,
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
